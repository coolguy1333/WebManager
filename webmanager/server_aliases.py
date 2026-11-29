"""Public addresses for replicas: replica1.<dashboard domain>, replica2…

A replica usually sits on the local network (http://192.168.10.116:8080),
which a browser outside that network can't open. The dashboard domain
(webmgr.dev) already reaches the primary, and so does every name under it,
so the primary serves replica1.webmgr.dev by passing it through to that
replica over the local network (its managed Nginx; see build_main_config).
The replica answers that name as its own dashboard.

Numbers are handed out by the primary the first time it sees a server
report itself as a replica, and kept: they live in the primary's database,
which every replica mirrors, so each replica knows the names too.

A number is released (and its name stops being answered, passed through,
routed through Cloudflare or health-checked) once its address no longer
belongs to a replica: it is this server (a replica that was promoted keeps
the number its old primary gave it), it now reports as a primary, or it
hasn't reported as a replica for STALE_DAYS days (its address changed, or the
server is gone). The primary records when each replica last reported
(server_aliases_seen) and releases numbers in its watchdog round.
"""

import json
import re
import socket
import time
from urllib.parse import urlsplit

from flask import current_app, request

from .db import get_setting, set_setting

SETTING = "server_aliases"
SEEN_SETTING = "server_aliases_seen"
PREFIX = "replica"
STALE_DAYS = 7
STALE_SECONDS = STALE_DAYS * 24 * 3600
SEEN_WRITE_SECONDS = 3600  # how often "last reported as a replica" is written
# What may be put into the Nginx config as an upstream: scheme://host[:port].
_UPSTREAM_RE = re.compile(r"^https?://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?$")
_IP_RE = re.compile(r"^(?:\d{1,3}(?:\.\d{1,3}){3}|\[?[0-9A-Fa-f:.]+\]?)$")


def load(database) -> dict[int, str]:
    """{number: server address} for every replica that has a number."""
    try:
        data = json.loads(get_setting(database, SETTING, "{}") or "{}")
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    result = {}
    for key, url in data.items():
        if str(key).isdigit() and isinstance(url, str) and _UPSTREAM_RE.fullmatch(url):
            result[int(key)] = url
    return result


def load_seen(database) -> dict[str, float]:
    """{server address: when it last reported as a replica (epoch)}."""
    try:
        data = json.loads(get_setting(database, SEEN_SETTING, "{}") or "{}")
    except ValueError:
        return {}
    return {url: float(when) for url, when in data.items()
            if isinstance(url, str) and isinstance(when, (int, float))} if isinstance(data, dict) else {}


def _save_seen(database, seen: dict[str, float]):
    set_setting(database, SEEN_SETTING, json.dumps({url: round(when) for url, when in sorted(seen.items())}))


def mark_seen(database, url: str, now: float | None = None) -> bool:
    """Record that this address just reported as a replica (written at most
    hourly, so polling doesn't keep writing the database). Returns whether it
    wrote."""
    now = now or time.time()
    seen = load_seen(database)
    if now - seen.get(url, 0) < SEEN_WRITE_SECONDS:
        return False
    seen[url] = now
    _save_seen(database, seen)
    database.commit()
    return True


def _is_replica_server() -> bool:
    try:
        manager = current_app.extensions.get("replication_manager")
    except RuntimeError:  # no app context
        return False
    return bool(manager is not None and manager.is_replica)


def release_reason(url: str, seen: dict, roles: dict, now: float, is_replica: bool) -> str | None:
    """Why this address's number should be released, or None to keep it."""
    if not is_replica and is_this_server(url):
        return "it is this server (it was a replica before it was promoted)"
    if roles.get(url) == "primary":
        return "it now reports as a primary"
    last = seen.get(url)
    if last is not None and now - last > STALE_SECONDS:
        return f"it hasn't reported as a replica for over {STALE_DAYS} days"
    return None


def prune(database, roles: dict[str, str], now: float | None = None) -> list[tuple[int, str, str]]:
    """On the primary: release every number whose address isn't a replica
    any more (see release_reason). ``roles`` is {address: role} from the
    servers it polls. An address with no record yet (from before 2.17) gets
    one now, so it has STALE_DAYS days to report. Returns [(number, address,
    reason)] released; commits."""
    now = now or time.time()
    aliases, seen = load(database), load_seen(database)
    released, changed = [], False
    for number, url in sorted(aliases.items()):
        if url not in seen:
            seen[url] = now
            changed = True
        reason = release_reason(url, seen, roles, now, is_replica=False)
        if reason:
            released.append((number, url, reason))
            aliases.pop(number)
            seen.pop(url, None)
            changed = True
    for url in [url for url in seen if url not in aliases.values()]:
        seen.pop(url)
        changed = True
    if changed:
        _save_seen(database, seen)
        if released:
            _save(database, aliases)
        database.commit()
    return released


def overview(database, roles: dict[str, str], names: dict[str, str] | None = None) -> list[dict]:
    """Every replica name with its server, for System → Servers: [{"number",
    "hostname", "url", "server", "last_seen", "releases"}]."""
    domain = base_domain(database)
    seen = load_seen(database)
    now = time.time()
    rows = []
    for number, url in sorted(load(database).items()):
        last = seen.get(url)
        rows.append({
            "number": number, "url": url, "hostname": f"{PREFIX}{number}.{domain}" if domain else None,
            "server": (names or {}).get(url) or url, "role": roles.get(url),
            "last_seen": last,
            "last_seen_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(last)) if last else None,
            "releases": release_reason(url, seen, roles, now, _is_replica_server())
            or (f"in {max(1, int((last + STALE_SECONDS - now) // 86400))} day(s) if it stops reporting"
                if last else None),
        })
    return rows


def _save(database, aliases: dict[int, str]):
    set_setting(database, SETTING, json.dumps({str(number): url for number, url in sorted(aliases.items())}))
    database.commit()


def assign(database, url: str) -> tuple[int, bool]:
    """The number for this server, giving it the next free one if it has
    none: (number, newly assigned). Raises ValueError for an unusable URL."""
    if not _UPSTREAM_RE.fullmatch(url or ""):
        raise ValueError(f"{url!r} can't be used as a replica address.")
    aliases = load(database)
    for number, existing in aliases.items():
        if existing == url:
            return number, False
    number = 1
    while number in aliases:
        number += 1
    aliases[number] = url
    _save(database, aliases)
    seen = load_seen(database)
    seen[url] = time.time()
    _save_seen(database, seen)
    database.commit()
    return number, True


def remove(database, url: str) -> bool:
    aliases = load(database)
    remaining = {number: existing for number, existing in aliases.items() if existing != url}
    if remaining == aliases:
        return False
    _save(database, remaining)
    seen = load_seen(database)
    if seen.pop(url, None) is not None:
        _save_seen(database, seen)
        database.commit()
    return True


def base_domain(database) -> str | None:
    """The dashboard domain replica names go under, or None (no dashboard
    domain, or it is an IP address)."""
    row = database.execute("SELECT name FROM dashboard_domains WHERE is_primary = 1").fetchone()
    name = (row["name"] if row else "").strip().lower().rstrip(".")
    if not name or _IP_RE.fullmatch(name) or "." not in name:
        return None
    return name


def _site_hostnames(database) -> set[str]:
    from .domains import site_hostnames

    names = set()
    for site in database.execute("SELECT * FROM sites").fetchall():
        names.update(name.lower() for name in site_hostnames(database, site))
    return names


def routes(database) -> list[tuple[str, str]]:
    """(hostname, server address) for every replica with a usable name. A
    name a hosted site already uses stays the site's."""
    domain = base_domain(database)
    if not domain:
        return []
    taken = _site_hostnames(database)
    # Until the primary's watchdog releases them: never a number for this
    # server's own address on a primary (a promoted replica's old number), or
    # one that hasn't reported as a replica for STALE_DAYS days.
    is_replica = _is_replica_server()
    seen, now = load_seen(database), time.time()
    return [
        (f"{PREFIX}{number}.{domain}", url)
        for number, url in sorted(load(database).items())
        if f"{PREFIX}{number}.{domain}" not in taken
        and not (seen.get(url) is not None and now - seen[url] > STALE_SECONDS)
        and (is_replica or not is_this_server(url))
    ]


def hostnames(database) -> list[str]:
    return [hostname for hostname, _url in routes(database)]


def public_urls(database, scheme: str) -> dict[str, str]:
    """{server address: its public dashboard address} for the Servers list."""
    return {url: f"{scheme}://{hostname}" for hostname, url in routes(database)}


def is_alias_host(database, host: str) -> bool:
    return (host or "").split(":")[0].lower().rstrip(".") in set(hostnames(database))


_THIS_SERVER_CACHE: dict[str, tuple[float, bool]] = {}
_THIS_SERVER_SECONDS = 60


def is_this_server(url: str) -> bool:
    """Whether an address points at this machine (it can bind that IP).
    Remembered for a minute: route lists are built often."""
    cached = _THIS_SERVER_CACHE.get(url)
    if cached and time.time() - cached[0] < _THIS_SERVER_SECONDS:
        return cached[1]
    answer = _binds(url)
    _THIS_SERVER_CACHE[url] = (time.time(), answer)
    return answer


def _binds(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for family, _type, _proto, _name, address in infos:
        try:
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                probe.bind((address[0], 0))
            return True
        except OSError:
            continue
    return False


def nginx_plan(database, is_replica: bool) -> tuple[list[str], list[tuple[str, str]]]:
    """(names this server answers as its own dashboard, (name, address) pairs
    it passes through to another server). A replica answers the names: the
    primary only sends it its own. A primary passes them on, except one that
    points at itself (a replica that was promoted keeps its old number)."""
    own, passed_on = [], []
    for hostname, url in routes(database):
        if is_replica or is_this_server(url):
            own.append(hostname)
        else:
            passed_on.append((hostname, url))
    return own, passed_on


def request_scheme() -> str:
    """http or https as the visitor sees it. WebManager listens only behind
    this server's own Nginx, which reports the visitor's scheme."""
    forwarded = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    if forwarded in ("http", "https") and (request.remote_addr or "") in ("127.0.0.1", "::1"):
        return forwarded
    return request.scheme
