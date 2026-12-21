"""Routing domains through a Cloudflare Tunnel automatically.

Off until a super admin fills in System > Settings > Cloudflare (API token,
account, tunnel, the zone the dashboard address lives in, and the service the
tunnel sends traffic to). Then every hostname WebManager answers on is routed
by itself: the dashboard's addresses, and every hostname a site or alias uses
on a verified own domain or a shared domain, domain roots included.

- If the hostname's zone is in the same Cloudflare account (one the token can
  see): a tunnel ingress rule for the hostname and a proxied CNAME to
  <tunnel>.cfargotunnel.com in that zone (a CNAME at a zone apex is flattened
  by Cloudflare). A CNAME from one account to a proxied hostname in another is
  refused by Cloudflare (error 1014), so:
- Otherwise: a Cloudflare for SaaS custom hostname on the dashboard's zone
  (HTTP certificate validation) and an ingress rule; the person adds a CNAME to
  the zone's fallback origin. Custom hostnames can't be wildcards outside
  Enterprise and cost money after the first 100, so there's one per hostname
  in use and a cap ("Most custom hostnames", 100).

Every sync reads what Cloudflare has (the zones once, the tunnel's
configuration once, each zone's DNS records once, the custom hostnames once)
and puts back whatever is missing: a deleted rule or record is re-added, the
service on WebManager's own rules follows the Service setting, and its rules
sit above every wildcard and other rule that would catch the same hostname. An
exact rule or a tunnel CNAME that is already there is adopted; a record that
points at WebManager another way (the dashboard address or the fallback
origin) is changed to the tunnel CNAME; anything else is left alone and
reported. A route is only Live when its rule and its DNS record (or custom
hostname) really exist.

The tunnel's configuration is replaced as a whole by the API, so it is always
read first, every other rule is kept in order and the catch-all stays last.
Rules and records WebManager made or adopted are recorded in cloudflare_routes
(replicas get it with the database); only those are ever removed, and a
dashboard route only when WebManager made it. When the person's own routes for
WebManager's addresses use a different service than the Service setting,
nothing is changed until they agree, so a wrong setting can't take working
routes down. Only the primary talks to Cloudflare, from a background worker
with retries; saving a site never waits for it. The token is stored encrypted
and never shown or logged; Cloudflare's messages are scrubbed before they're
saved.
"""

import base64
import hashlib
import json
import re
import threading
import time
from collections import Counter
from datetime import datetime, timezone

import requests
from cryptography.fernet import Fernet, InvalidToken
from flask import current_app

from .db import get_db, get_setting, set_setting
from .redact import scrub

API = "https://api.cloudflare.com/client/v4"
TIMEOUT = 15
TOKEN_SETTING = "cloudflare_api_token"
ACCOUNT_SETTING = "cloudflare_account_id"
TUNNEL_SETTING = "cloudflare_tunnel_id"
ZONE_SETTING = "cloudflare_zone_id"
SERVICE_SETTING = "cloudflare_service"
CAP_SETTING = "cloudflare_max_custom_hostnames"
LAST_SYNC_SETTING = "cloudflare_last_sync"
REPORT_SETTING = "cloudflare_report"
ZONES_SETTING = "cloudflare_zones"
FALLBACK_SETTING = "cloudflare_fallback_origin"
TUNNEL_INFO_SETTING = "cloudflare_tunnel_info"
# Other tunnels in the account and their exact hostnames (read every few minutes).
OTHER_TUNNELS_SETTING = "cloudflare_other_tunnels"
# DNS records WebManager made for exact rules in its tunnel that aren't its own
# addresses (someone's hand-made route with no record): {hostname: {zone, id}}.
EXTRA_RECORDS_SETTING = "cloudflare_extra_records"
# The gateway (deploy/debian/nginx-sites.conf) listens on 80 and 8080; 8080 is
# also where the dashboard's exact server_name answers, so that's the default.
DEFAULT_SERVICE = "http://localhost:8080"
DEFAULT_CAP = 100
SYNC_SECONDS = 60
RETRY_FIRST_SECONDS = 60
RETRY_MAX_SECONDS = 3600
CACHE_SECONDS = 600
CATCH_ALL = {"service": "http_status:404"}
MANAGED_COMMENT = "Managed by WebManager"
# Records a CNAME can't share a name with (Cloudflare refuses the CNAME).
BLOCKING_TYPES = {"A", "AAAA", "CNAME"}

SETTINGS_KEYS = (TOKEN_SETTING, ACCOUNT_SETTING, TUNNEL_SETTING, ZONE_SETTING, SERVICE_SETTING, CAP_SETTING)
CACHE_KEYS = (REPORT_SETTING, ZONES_SETTING, FALLBACK_SETTING, TUNNEL_INFO_SETTING, OTHER_TUNNELS_SETTING)

STATUS_LABELS = {
    "live": "Live",
    "waiting": "Waiting for Cloudflare",
    "needs_dns": "Needs your DNS change",
    "error": "Error",
    "waiting_cap": "Can't go live yet",
}
# The same states as the routes report names them for super admins.
REPORT_LABELS = {
    "live": "Live",
    "waiting": "Waiting for the next sync",
    "needs_dns": "Waiting for DNS",
    "error": "Error",
    "waiting_cap": "Waiting for cap",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS cloudflare_routes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hostname TEXT NOT NULL COLLATE NOCASE UNIQUE,
    domain_id INTEGER,
    kind TEXT NOT NULL CHECK(kind IN ('saas', 'tunnel_dns')),
    zone_id TEXT,
    custom_hostname_id TEXT,
    dns_record_id TEXT,
    ingress_added INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'waiting',
    last_error TEXT,
    dns_needed TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS cloudflare_routes_domain_idx ON cloudflare_routes(domain_id);
"""

# 2.12: ingress_added now means "the rule is WebManager's" (made or adopted)
# and dns_record_id "the record is WebManager's"; rule_made / dns_made say
# WebManager created them (a dashboard route is only removed then).
EXTRA_COLUMNS = (
    ("rule_made", "INTEGER NOT NULL DEFAULT 0"),
    ("dns_made", "INTEGER NOT NULL DEFAULT 0"),
    ("dashboard", "INTEGER NOT NULL DEFAULT 0"),
    ("service", "TEXT"),
    ("rule_ok", "INTEGER NOT NULL DEFAULT 0"),
    ("dns_ok", "INTEGER NOT NULL DEFAULT 0"),
)


class CloudflareError(RuntimeError):
    pass


def ensure_tables(database):
    database.executescript(SCHEMA)
    columns = {row["name"] for row in database.execute("PRAGMA table_info(cloudflare_routes)").fetchall()}
    for column, definition in EXTRA_COLUMNS:
        if column in columns:
            continue
        database.execute(f"ALTER TABLE cloudflare_routes ADD COLUMN {column} {definition}")
        if column == "rule_made":
            database.execute("UPDATE cloudflare_routes SET rule_made = ingress_added")
        elif column == "dns_made":
            database.execute("UPDATE cloudflare_routes SET dns_made = 1 WHERE dns_record_id IS NOT NULL")


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def _fernet() -> Fernet:
    digest = hashlib.sha256(b"webmanager-cloudflare:" + str(current_app.config["SECRET_KEY"]).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _token(database) -> str | None:
    stored = get_setting(database, TOKEN_SETTING)
    if not stored:
        return None
    try:
        return _fernet().decrypt(stored.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return None


def settings(database) -> dict:
    """The saved settings, without the token (only whether one is saved)."""
    try:
        cap = int(get_setting(database, CAP_SETTING) or DEFAULT_CAP)
    except ValueError:
        cap = DEFAULT_CAP
    return {
        "has_token": bool(get_setting(database, TOKEN_SETTING)),
        "account_id": get_setting(database, ACCOUNT_SETTING) or "",
        "tunnel_id": get_setting(database, TUNNEL_SETTING) or "",
        "zone_id": get_setting(database, ZONE_SETTING) or "",
        "service": get_setting(database, SERVICE_SETTING) or DEFAULT_SERVICE,
        "max_custom_hostnames": cap,
    }


def enabled(database) -> bool:
    values = settings(database)
    return bool(values["has_token"] and values["account_id"] and values["tunnel_id"] and values["zone_id"])


_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_TUNNEL_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]{20,200}$")
_SERVICE_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]+(:[0-9]{1,5})?/?$")


def save_settings(database, form) -> bool:
    """Store the Cloudflare settings (super admins). A blank token keeps the
    saved one; a blank account ID turns the feature off. Returns whether it is
    now on. Raises ValueError."""
    account = (form.get("account_id") or "").strip()
    if not account:
        for key in SETTINGS_KEYS + CACHE_KEYS:
            set_setting(database, key, None)
        return False
    tunnel = (form.get("tunnel_id") or "").strip().lower()
    zone = (form.get("zone_id") or "").strip().lower()
    token = (form.get("api_token") or "").strip()
    service = (form.get("service") or "").strip() or DEFAULT_SERVICE
    if not _ID_RE.fullmatch(account):
        raise ValueError("The account ID is 32 letters and digits (Cloudflare dashboard → the account's overview).")
    if not _TUNNEL_RE.fullmatch(tunnel):
        raise ValueError("The tunnel ID looks like 6ff42ae2-765d-4adf-8112-31c55c1551ef (Networking → Tunnels).")
    if not _ID_RE.fullmatch(zone):
        raise ValueError("The zone ID is 32 letters and digits (the zone's overview page, under API).")
    if token and not _TOKEN_RE.fullmatch(token):
        raise ValueError("That doesn't look like a Cloudflare API token.")
    if not token and not get_setting(database, TOKEN_SETTING):
        raise ValueError("Paste the API token too.")
    if not _SERVICE_RE.fullmatch(service):
        raise ValueError("The service looks like http://localhost:8080.")
    try:
        cap = int((form.get("max_custom_hostnames") or str(DEFAULT_CAP)).strip())
    except ValueError:
        raise ValueError("Most custom hostnames must be a number.") from None
    if not 0 <= cap <= 50000:
        raise ValueError("Most custom hostnames must be between 0 and 50000.")
    changed_target = (get_setting(database, ACCOUNT_SETTING) != account.lower()
                      or get_setting(database, TUNNEL_SETTING) != tunnel
                      or get_setting(database, ZONE_SETTING) != zone or bool(token))
    set_setting(database, ACCOUNT_SETTING, account.lower())
    set_setting(database, TUNNEL_SETTING, tunnel)
    set_setting(database, ZONE_SETTING, zone)
    set_setting(database, SERVICE_SETTING, service.rstrip("/"))
    set_setting(database, CAP_SETTING, str(cap))
    if token:
        set_setting(database, TOKEN_SETTING, _fernet().encrypt(token.encode()).decode("ascii"))
    if changed_target:
        # What was read with the old account, tunnel, zone or token no longer applies.
        for key in CACHE_KEYS:
            set_setting(database, key, None)
    return True


def _json_setting(database, key):
    raw = get_setting(database, key)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _set_json(database, key, value):
    text = json.dumps(value, sort_keys=True)
    if get_setting(database, key) != text:
        set_setting(database, key, text)


# ---------------------------------------------------------------------------
# The API
# ---------------------------------------------------------------------------
class Client:
    def __init__(self, token: str):
        self._token = token

    def _clean(self, text) -> str:
        return scrub(text, 300, hide=(self._token,)) or ""

    def request(self, method: str, path: str, **kwargs) -> dict:
        """Cloudflare's whole answer (a dict). Raises CloudflareError."""
        try:
            answer = requests.request(
                method, f"{API}{path}", timeout=TIMEOUT,
                headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json",
                         "User-Agent": "WebManager"},
                **kwargs,
            )
        except requests.RequestException as exc:
            raise CloudflareError(f"Cloudflare couldn't be reached ({exc.__class__.__name__}).") from None
        try:
            data = answer.json()
        except ValueError:
            data = {}
        if answer.status_code >= 400 or not (isinstance(data, dict) and data.get("success", True)):
            errors = data.get("errors") if isinstance(data, dict) else None
            detail = "; ".join(
                f"{error.get('message')} ({error.get('code')})" for error in errors if isinstance(error, dict)
            ) if isinstance(errors, list) and errors else f"HTTP {answer.status_code}"
            raise CloudflareError(self._clean(f"Cloudflare said: {detail}"))
        return data if isinstance(data, dict) else {}

    def call(self, method: str, path: str, **kwargs):
        return self.request(method, path, **kwargs).get("result")

    def pages(self, path: str, params: dict | None = None, per_page: int = 100, max_pages: int = 50) -> list[dict]:
        """Every item of a paginated list (objects only)."""
        items, page = [], 1
        while True:
            data = self.request("GET", path, params={**(params or {}), "page": page, "per_page": per_page})
            result = data.get("result")
            if not isinstance(result, list):
                break
            items.extend(item for item in result if isinstance(item, dict))
            info = data.get("result_info") if isinstance(data.get("result_info"), dict) else {}
            total = info.get("total_pages")
            if not result or not isinstance(total, int) or page >= total or page >= max_pages:
                break
            page += 1
        return items


def client(database) -> Client | None:
    token = _token(database)
    return Client(token) if token else None


def tunnel_target(database) -> str:
    return f"{settings(database)['tunnel_id']}.cfargotunnel.com"


def _name(value) -> str:
    """A DNS name as compared here: lower case, no trailing dot."""
    return str(value or "").strip().lower().rstrip(".")


def _service(value) -> str:
    return str(value or "").strip().lower().rstrip("/")


def _host(rule) -> str:
    return _name(rule.get("hostname")) if isinstance(rule, dict) else ""


def _is_catch_all(rule) -> bool:
    return isinstance(rule, dict) and not rule.get("hostname") and not rule.get("path")


def _mapping(value) -> dict:
    """Cloudflare's result when it's an object, else {} (never crash on an
    unexpected answer)."""
    return value if isinstance(value, dict) else {}


def _now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _under(hostname: str, domain: str) -> bool:
    return hostname == domain or hostname.endswith(f".{domain}")


def _wildcard_covers(rule_host: str, hostname: str) -> bool:
    """cloudflared's matching: "*.example.com" matches any name ending in
    ".example.com" (not example.com itself)."""
    return rule_host.startswith("*.") and hostname.endswith(rule_host[1:])


def _record_text(record) -> str:
    return f"{record.get('type')} record → {record.get('content')}"


def _cached(database, key, api, fetch, refresh=False, write=True):
    """A small Cloudflare answer kept for CACHE_SECONDS in a setting."""
    cached = _json_setting(database, key) or {}
    if api is not None and (refresh or time.time() - float(cached.get("checked") or 0) > CACHE_SECONDS):
        try:
            cached = {**fetch(api), "checked": time.time()}
        except CloudflareError as exc:
            cached = {"error": str(exc), "checked": time.time()}
        if write:
            _set_json(database, key, cached)
    return cached


def fallback_origin(database, api=None, refresh=False, write=True) -> dict:
    """{"origin", "status"} of Cloudflare for SaaS on the dashboard's zone
    (or {"error"}), read through a short cache."""
    zone = settings(database)["zone_id"]

    def fetch(api_):
        result = _mapping(api_.call("GET", f"/zones/{zone}/custom_hostnames/fallback_origin"))
        return {"origin": _name(result.get("origin")), "status": str(result.get("status") or "")}

    return _cached(database, FALLBACK_SETTING, api, fetch, refresh, write)


def cname_target(database) -> str | None:
    """Where other people's domains must CNAME to: the SaaS zone's active
    fallback origin, or None when there isn't one."""
    found = fallback_origin(database)
    return found["origin"] if found.get("status") == "active" and found.get("origin") else None


def tunnel_info(database, api=None, refresh=False, write=True) -> dict:
    values = settings(database)

    def fetch(api_):
        tunnel = _mapping(api_.call("GET", f"/accounts/{values['account_id']}/cfd_tunnel/{values['tunnel_id']}"))
        local = tunnel.get("remote_config") is False or tunnel.get("config_src") == "local"
        return {"name": str(tunnel.get("name") or ""), "local": local}

    return _cached(database, TUNNEL_INFO_SETTING, api, fetch, refresh, write)


def zone_of(zones: dict, hostname: str) -> tuple[str | None, str | None]:
    """(zone id, zone name) of the longest zone that holds the hostname."""
    labels = _name(hostname).split(".")
    for start in range(len(labels) - 1):
        candidate = ".".join(labels[start:])
        if candidate in zones:
            return zones[candidate], candidate
    return None, None


def known_zones(database) -> dict:
    """{zone name: id} the token could see at the last sync."""
    found = _json_setting(database, ZONES_SETTING)
    return {_name(zone.get("name")): zone.get("id") for zone in found if isinstance(zone, dict)} \
        if isinstance(found, list) else {}


def domain_zone(database, name: str) -> str | None:
    """The zone (in WebManager's Cloudflare account) holding a domain, as of
    the last sync, or None."""
    return zone_of(known_zones(database), name)[1]


# ---------------------------------------------------------------------------
# What should be routed
# ---------------------------------------------------------------------------
def addresses(database) -> tuple[dict[str, dict], list[dict]]:
    """({hostname: {"domain_id", "dashboard", "shared", "domain"}} to route,
    [{"hostname", "site", "reason"}] of site addresses that aren't routed)."""
    from .domains import binding_hostname, dashboard_hostnames, site_domain_bindings

    domains = {row["id"]: row for row in database.execute("SELECT * FROM domains").fetchall()}
    by_name = {_name(row["name"]): row for row in domains.values()}
    base = _name(current_app.config.get("SITE_BASE_DOMAIN"))
    dashboards = {_name(name) for name in dashboard_hostnames(database)}
    wanted, skipped = {}, []
    for site in database.execute("SELECT * FROM sites ORDER BY id").fetchall():
        for binding in site_domain_bindings(database, site):
            hostname = _name(binding_hostname(site, binding))
            if not hostname or hostname in dashboards or hostname in wanted:
                continue
            domain = domains.get(binding.get("domain_id")) or by_name.get(_name(binding.get("domain")))
            if domain is None:
                if base and _name(binding.get("domain")) == base:
                    # A site from before domains were listed, on the configured base domain.
                    wanted[hostname] = {"domain_id": None, "dashboard": False, "shared": True, "domain": base}
                else:
                    skipped.append({"hostname": hostname, "site": site["name"],
                                    "reason": f"{binding.get('domain')} isn't listed under System → Domains."})
                continue
            if domain["owner_user_id"] is not None and not domain["verified_at"]:
                skipped.append({"hostname": hostname, "site": site["name"],
                                "reason": f"{domain['name']} isn't verified yet."})
                continue
            wanted[hostname] = {"domain_id": domain["id"], "dashboard": False,
                                "shared": domain["owner_user_id"] is None, "domain": _name(domain["name"])}
    shared = sorted((_name(row["name"]) for row in domains.values() if row["owner_user_id"] is None),
                    key=len, reverse=True)
    from . import server_aliases

    # The dashboard's addresses, and each replica's (replica1.<dashboard
    # domain>…, which the primary passes on to it): routed like the
    # dashboard, and only removed when WebManager made them.
    for name, role in [(name, "dashboard") for name in sorted(dashboards)] + [
            (_name(name), "replica") for name in server_aliases.hostnames(database)]:
        if not name or name in wanted:
            continue
        parent = next((domain for domain in shared if _under(name, domain)), None)
        wanted[name] = {"domain_id": by_name[parent]["id"] if parent else None, "dashboard": True,
                        "shared": True, "domain": parent or name, "role": role}
    return wanted, skipped


def desired_hostnames(database) -> dict[str, dict]:
    return addresses(database)[0]


def routes_for_domain(database, domain_id) -> list[dict]:
    rows = database.execute(
        "SELECT * FROM cloudflare_routes WHERE domain_id = ? ORDER BY hostname", (domain_id,)
    ).fetchall()
    return [_route_view(row) for row in rows]


def _route_view(row) -> dict:
    try:
        dns = json.loads(row["dns_needed"]) if row["dns_needed"] else []
    except ValueError:
        dns = []
    return {"hostname": row["hostname"], "kind": row["kind"], "status": row["status"],
            "label": STATUS_LABELS.get(row["status"], row["status"]), "error": row["last_error"], "dns": dns}


def report(database) -> dict | None:
    return _json_setting(database, REPORT_SETTING)


def summary(database) -> dict:
    rows = database.execute("SELECT status, kind FROM cloudflare_routes").fetchall()
    values = settings(database)
    saas = sum(row["kind"] == "saas" and row["status"] != "waiting_cap" for row in rows)
    return {
        "total": len(rows),
        "live": sum(row["status"] == "live" for row in rows),
        "problems": sum(row["status"] in ("error", "needs_dns") for row in rows),
        "custom_hostnames": saas,
        "cap": values["max_custom_hostnames"],
        "capped": [row for row in database.execute(
            "SELECT hostname FROM cloudflare_routes WHERE status = 'waiting_cap' ORDER BY hostname").fetchall()],
        "last_sync": get_setting(database, LAST_SYNC_SETTING),
        "report": report(database),
        "cname_target": cname_target(database),
    }


# ---------------------------------------------------------------------------
# The tunnel's rules (pure functions, so they're easy to test)
# ---------------------------------------------------------------------------
def unrouted(rules: list, hostnames) -> set:
    """The hostnames no rule in the tunnel matches (no exact rule, no
    wildcard covering them): giving one of these a route can't change how
    anything that works today is routed."""
    exact = {_host(rule) for rule in rules if _host(rule) and not _host(rule).startswith("*")}
    wildcards = [_host(rule) for rule in rules if _host(rule).startswith("*.")]
    return {name for name in hostnames
            if name not in exact and not any(_wildcard_covers(wildcard, name) for wildcard in wildcards)}


def plan_ingress(rules: list, wanted: set, remove: set, service: str) -> tuple[list, set]:
    """The tunnel's new rules: WebManager's exact-host rules for ``wanted``
    first (an existing exact rule for one is adopted, its originRequest kept,
    its service set to ``service``), then everyone else's rules in their order
    and the catch-all last. A rule with a path for one of WebManager's
    hostnames stays above it (it is more specific). The first exact rule for
    each hostname in ``remove`` is dropped. Returns (rules, hostnames whose
    existing rule was taken)."""
    catch_all = None
    body = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        if _is_catch_all(rule):
            catch_all = rule
        else:
            body.append(rule)
    ours, taken, kept, dropped = {}, set(), [], set()
    for rule in body:
        host = _host(rule)
        plain = bool(host) and not rule.get("path") and not host.startswith("*")
        if plain and host in wanted and host not in ours:
            ours[host] = rule
            taken.add(host)
        elif plain and host in remove and host not in dropped:
            dropped.add(host)
        else:
            kept.append(rule)
    fixed = {}
    for host in wanted:
        rule = dict(ours.get(host) or {"originRequest": {}})
        rule["hostname"] = host
        rule["service"] = service
        fixed[host] = rule
    above = [rule for rule in kept if rule.get("path") and _host(rule) in wanted]
    rest = [rule for rule in kept if not (rule.get("path") and _host(rule) in wanted)]
    return above + [fixed[host] for host in sorted(fixed)] + rest + [catch_all or dict(CATCH_ALL)], taken


def service_conflict(rules: list, wanted: set, owned: set, service: str, ignore=()) -> str | None:
    """The service the person's own routes for WebManager's hostnames use (an
    exact rule WebManager would adopt, or a wildcard its rules would jump
    above), when the Service setting matches none of them; else None.
    ``ignore``: hostnames whose own routes say nothing about the Service (a
    replica's address may well be routed straight to that replica)."""
    seen = Counter()
    for rule in rules:
        host = _host(rule)
        if not host or host in owned or host in ignore or rule.get("path"):
            continue
        value = _service(rule.get("service"))
        if not value.startswith(("http://", "https://")):
            continue
        if host in wanted or (host.startswith("*.") and any(_wildcard_covers(host, name) for name in wanted)):
            seen[value] += 1
    if not seen or _service(service) in seen:
        return None
    return seen.most_common(1)[0][0]


# ---------------------------------------------------------------------------
# Syncing (the primary only)
# ---------------------------------------------------------------------------
class Syncer:
    """One sync: read what Cloudflare has, work out what WebManager's routes
    need, change Cloudflare to match (unless ``dry_run``), and write the
    routes report."""

    def __init__(self, database, api: Client, dry_run: bool = False):
        self.database = database
        self.api = api
        self.dry_run = dry_run
        self.values = settings(database)
        self.target = tunnel_target(database)
        self.zones: dict[str, str] = {}
        self.config: dict = {}
        self.rules: list = []
        self.dns: dict[str, list] = {}
        self.dns_errors: dict[str, str] = {}
        self.custom: dict[str, dict] | None = None
        self.custom_error: str | None = None
        self.fallback: dict = {}
        self.tunnel: dict = {}
        self._targets: set | None = None
        self.other_tunnels: list[dict] = []
        self._kept: set = set()

    # -- reading -----------------------------------------------------------
    def read_zones(self):
        found = self.api.pages("/zones", {"account.id": self.values["account_id"]}, per_page=50)
        self.zones = {_name(zone.get("name")): str(zone.get("id")) for zone in found if zone.get("name")}

    def config_path(self) -> str:
        return f"/accounts/{self.values['account_id']}/cfd_tunnel/{self.values['tunnel_id']}/configurations"

    def read_config(self):
        current = _mapping(self.api.call("GET", self.config_path()))
        self.config = dict(_mapping(current.get("config")))
        self.rules = [rule for rule in (self.config.get("ingress") or []) if isinstance(rule, dict)]

    def read_dns(self, zone_id: str):
        try:
            self.dns[zone_id] = self.api.pages(f"/zones/{zone_id}/dns_records", per_page=1000, max_pages=20)
        except CloudflareError as exc:
            self.dns_errors[zone_id] = str(exc)

    def read_other_tunnels(self, refresh=False) -> list[dict]:
        """The account's other tunnels: [{"id", "name", "local", "hosts",
        "error"}], their exact hostnames read from their configuration
        (remotely managed ones). Kept for CACHE_SECONDS."""
        cached = _json_setting(self.database, OTHER_TUNNELS_SETTING) or {}
        if not refresh and time.time() - float(cached.get("checked") or 0) < CACHE_SECONDS \
                and isinstance(cached.get("tunnels"), list):
            return cached["tunnels"]
        account = self.values["account_id"]
        tunnels = []
        try:
            found = self.api.pages(f"/accounts/{account}/cfd_tunnel", {"is_deleted": "false"}, per_page=50,
                                   max_pages=10)
        except CloudflareError as exc:
            return [{"id": "", "name": "", "local": False, "hosts": [], "error": f"Tunnels couldn't be listed: {exc}"}]
        for tunnel in found:
            tunnel_id = str(tunnel.get("id") or "").lower()
            if not tunnel_id or tunnel_id == self.values["tunnel_id"]:
                continue
            entry = {"id": tunnel_id, "name": str(tunnel.get("name") or tunnel_id[:8]), "hosts": [], "error": None,
                     "local": tunnel.get("remote_config") is False or tunnel.get("config_src") == "local"}
            if not entry["local"]:
                try:
                    config = _mapping(_mapping(self.api.call(
                        "GET", f"/accounts/{account}/cfd_tunnel/{tunnel_id}/configurations")).get("config"))
                    entry["hosts"] = sorted({_host(rule) for rule in (config.get("ingress") or [])
                                             if isinstance(rule, dict) and _host(rule)
                                             and not _host(rule).startswith("*") and not rule.get("path")})
                except CloudflareError as exc:
                    entry["error"] = str(exc)
            tunnels.append(entry)
        if not self.dry_run or refresh:
            _set_json(self.database, OTHER_TUNNELS_SETTING, {"checked": time.time(), "tunnels": tunnels})
        return tunnels

    def has_record(self, hostname: str) -> bool | None:
        """Whether a name has a DNS record of its own (A, AAAA or CNAME);
        None when its zone can't be read."""
        zone_id, _ = self.zone_for(hostname)
        if not zone_id or zone_id in self.dns_errors or zone_id not in self.dns:
            return None
        return any(record.get("type") in BLOCKING_TYPES for record in self.records(zone_id, hostname))

    def read_custom(self):
        try:
            found = self.api.pages(f"/zones/{self.values['zone_id']}/custom_hostnames", per_page=50)
            self.custom = {_name(item.get("hostname")): item for item in found if item.get("hostname")}
        except CloudflareError as exc:
            self.custom_error = str(exc)

    def zone_for(self, hostname: str) -> tuple[str | None, str | None]:
        return zone_of(self.zones, hostname)

    def records(self, zone_id: str, name: str) -> list[dict]:
        return [record for record in self.dns.get(zone_id, []) if _name(record.get("name")) == name]

    def webmanager_targets(self) -> set:
        """Names a record can point at to reach WebManager some other way:
        the dashboard's addresses and the SaaS fallback origin."""
        if self._targets is None:
            from .domains import dashboard_hostname, dashboard_hostnames

            names = {_name(name) for name in dashboard_hostnames(self.database)} | {_name(dashboard_hostname())}
            if self.fallback.get("origin"):
                names.add(self.fallback["origin"])
            self._targets = {name for name in names if name}
        return self._targets

    def uses_tunnel(self, record) -> bool:
        return record.get("type") == "CNAME" and _name(record.get("content")) in (
            {self.target} | self.webmanager_targets())

    # -- custom hostnames --------------------------------------------------
    def custom_hostname_state(self, hostname: str, result: dict) -> tuple[str, list, str | None]:
        """(status, DNS records the person must add, error) from Cloudflare's
        answer."""
        if result.get("status") == "active" and _mapping(result.get("ssl")).get("status") == "active":
            return "live", [], None
        errors = " ".join(str(error) for error in (result.get("verification_errors") or []))
        records, problem = [], None
        if "cname" in errors.lower() or result.get("status") in ("pending", "moved"):
            target = self.fallback.get("origin") if self.fallback.get("status") == "active" else None
            if target:
                records.append({"type": "CNAME", "name": hostname, "value": target})
            else:
                problem = ("Cloudflare for SaaS has no active fallback origin yet, so there's no address to point "
                           "a CNAME at. A super admin sets one under SSL/TLS → Custom Hostnames.")
            ownership = _mapping(result.get("ownership_verification"))
            if ownership.get("name") and ownership.get("value"):
                records.append({"type": str(ownership.get("type") or "txt").upper(), "name": ownership["name"],
                                "value": ownership["value"]})
            return ("needs_dns" if errors or problem else "waiting"), records, problem
        return "waiting", records, None

    # -- one sync ------------------------------------------------------------
    def run(self) -> dict:
        database = self.database
        wanted, skipped = addresses(database)
        rows = {row["hostname"].lower(): row for row in database.execute("SELECT * FROM cloudflare_routes")}
        now = time.time()
        try:
            self.read_zones()
            self.read_config()
        except CloudflareError as exc:
            if not self.dry_run:
                self._fail_all(wanted, rows, exc)
                set_setting(database, LAST_SYNC_SETTING, _now_text())
                database.commit()
            raise
        self.tunnel = tunnel_info(database, self.api, write=not self.dry_run)
        self.fallback = fallback_origin(database, self.api, write=not self.dry_run)
        if not self.dry_run:
            _set_json(database, ZONES_SETTING, [{"id": zone_id, "name": name}
                                                for name, zone_id in sorted(self.zones.items())])

        # Which zones' DNS to read: every wanted hostname's, every route
        # being removed, and every wildcard rule's (for the report).
        zones_needed = set()
        for hostname in wanted:
            zone_id, _ = self.zone_for(hostname)
            if zone_id:
                zones_needed.add(zone_id)
        for hostname, row in rows.items():
            if hostname not in wanted and row["kind"] == "tunnel_dns" and row["zone_id"] and row["dns_record_id"]:
                zones_needed.add(row["zone_id"])
        # Every exact name in every tunnel (does it have a DNS record?), and
        # every wildcard rule's domain (for the report).
        self.other_tunnels = self.read_other_tunnels(refresh=self.dry_run)
        names = [_host(rule) for rule in self.rules] + [
            host for tunnel in self.other_tunnels for host in tunnel["hosts"]]
        for host in names:
            if host:
                zone_id, _ = self.zone_for(host[2:] if host.startswith("*.") else host)
                if zone_id:
                    zones_needed.add(zone_id)
        extras = _json_setting(database, EXTRA_RECORDS_SETTING) or {}
        zones_needed.update(item.get("zone") for item in extras.values() if item.get("zone"))
        for zone_id in sorted(zones_needed):
            self.read_dns(zone_id)
        plans = {hostname: self._plan(hostname, info, rows.get(hostname), now)
                 for hostname, info in sorted(wanted.items())}
        if any(plan["kind"] == "saas" for plan in plans.values()) or any(
                row["kind"] == "saas" and row["custom_hostname_id"] for row in rows.values()):
            self.read_custom()
        self._plan_custom(plans, rows, now)

        owned = {hostname for hostname, row in rows.items() if row["ingress_added"]}
        rule_wanted = {hostname for hostname, plan in plans.items() if plan["rule"]}
        replicas = {hostname for hostname, info in wanted.items() if info.get("role") == "replica"}
        conflict = service_conflict(self.rules, rule_wanted, owned, self.values["service"], ignore=replicas)
        local = bool(self.tunnel.get("local"))
        hold = self.dry_run
        # While the Service setting disagrees with the person's own routes,
        # nothing that's routed today changes (no adopting, re-ordering or
        # service fixes). Addresses nothing routes yet still get their route
        # and DNS record: that can't break anything that works.
        # A replica's address the person routes straight to that replica
        # (their own exact rule with another service) stays as it is.
        setting = _service(self.values["service"])
        self._kept = {host for host in replicas & rule_wanted if host not in owned and any(
            _host(rule) == host and not rule.get("path") and _service(rule.get("service")) != setting
            and _service(rule.get("service")).startswith(("http://", "https://")) for rule in self.rules)}
        routable = rule_wanted - self._kept
        fresh = unrouted(self.rules, routable) if conflict else set(routable)
        result = {"added": 0, "removed": 0, "errors": 0, "paused": conflict}

        # DNS records and custom hostnames for wanted hostnames.
        if not hold:
            for hostname, plan in plans.items():
                if conflict and (hostname not in fresh and plan["kind"] == "tunnel_dns"
                                 or (plan["dns_action"] or ("",))[0] == "replace"):
                    continue
                self._apply_dns(plan, result)
                self._apply_custom(plan, result)

        # Routes no longer wanted.
        remove, forget = set(), []
        if not hold:
            for hostname, row in rows.items():
                if hostname in wanted:
                    continue
                if self._remove_records(row, result):
                    rule_ours = bool(row["ingress_added"]) and (not row["dashboard"] or bool(row["rule_made"]))
                    if rule_ours:
                        remove.add(hostname)
                    forget.append(row)
            # A route WebManager made for a name whose DNS now points at
            # another tunnel is never used: take it out.
            for hostname, plan in plans.items():
                row = plan["row"]
                if plan["elsewhere"] and row is not None and row["ingress_added"] and row["rule_made"]:
                    remove.add(hostname)

        # The tunnel: at most one write for everything.
        new_rules, taken = plan_ingress(self.rules, routable if not conflict else fresh, remove,
                                        self.values["service"])
        final_rules, tunnel_error = self.rules, None
        if not hold and not local and new_rules != self.rules:
            config = dict(self.config)
            config["ingress"] = new_rules
            try:
                self.api.call("PUT", self.config_path(), json={"config": config})
            except CloudflareError as exc:
                tunnel_error = f"Tunnel: {exc}"
                result["errors"] += 1
            else:
                final_rules = new_rules
        elif not hold and not local:
            final_rules = new_rules
        applied = final_rules is new_rules
        present, services = set(), {}
        for rule in final_rules:
            host = _host(rule)
            if host and not rule.get("path") and host not in present:
                present.add(host)
                services[host] = rule.get("service")

        for hostname, plan in plans.items():
            plan["rule_ok"] = hostname in present or bool(plan["elsewhere"])
            plan["service"] = services.get(hostname) if not plan["elsewhere"] else f"tunnel {plan['elsewhere']}"
            row = plan["row"]
            if plan["elsewhere"]:
                # Routed by the other tunnel. WebManager's own rule here (if
                # any) is gone once the tunnel change went through.
                keep_flags = row is not None and hostname in present and hostname in remove
                plan["ingress_added"] = row["ingress_added"] if keep_flags else 0
                plan["rule_made"] = row["rule_made"] if keep_flags else 0
            elif applied and plan["rule"] and hostname in fresh:
                # The rule is WebManager's now: made by it, or adopted.
                plan["ingress_added"] = 1
                if hostname in taken:
                    plan["rule_made"] = row["rule_made"] if row is not None and row["ingress_added"] else 0
                else:
                    plan["rule_made"] = 1
                    result["added"] += 1
            elif row is not None and plan["rule_ok"]:
                plan["ingress_added"], plan["rule_made"] = row["ingress_added"], row["rule_made"]
            else:
                plan["ingress_added"] = plan["rule_made"] = 0
            self._finish(plan, tunnel_error=tunnel_error if plan["rule"] and not plan["rule_ok"] else None,
                         held=hold, local=local)

        no_dns = self._tunnel_names_without_dns(final_rules, wanted, extras, hold, result)

        if not self.dry_run:
            for plan in plans.values():
                self._store(plan)
                if plan["status"] == "error":
                    result["errors"] += 1
            for row in forget:
                if row["hostname"].lower() in present and row["hostname"].lower() in remove:
                    continue  # its rule is still there: try again next time
                database.execute("DELETE FROM cloudflare_routes WHERE id = ?", (row["id"],))
                result["removed"] += 1
            set_setting(database, LAST_SYNC_SETTING, _now_text())

        made = self.build_report(plans, wanted, skipped, final_rules, conflict, local, no_dns)
        _set_json(database, REPORT_SETTING, made)
        database.commit()
        result["report"] = made
        return result

    # -- exact tunnel names with no DNS record -------------------------------------
    def _tunnel_names_without_dns(self, final_rules, wanted, extras, hold, result) -> list[dict]:
        """Every exact hostname in a tunnel that has no DNS record of its own
        (without a wildcard record nobody can reach it). In WebManager's own
        tunnel, WebManager adds the proxied CNAME (and removes it once that
        rule is gone); for other tunnels it's reported, with a button."""
        database = self.database
        found = []
        ours = sorted({_host(rule) for rule in final_rules
                       if _host(rule) and not _host(rule).startswith("*") and not rule.get("path")})
        for hostname in ours:
            if hostname in wanted:
                continue  # WebManager's own addresses are planned above
            has = self.has_record(hostname)
            entry = {"hostname": hostname, "tunnel_id": self.values["tunnel_id"], "tunnel": "this tunnel",
                     "ours": True, "record": f"CNAME {hostname} → {self.target} (proxied)", "state": "missing"}
            if has is None:
                entry["state"] = "unknown"
            elif has:
                if hostname in extras:
                    entry["state"] = "added"
                    found.append(entry)
                continue
            elif not hold:
                zone_id, _ = self.zone_for(hostname)
                try:
                    record = _mapping(self.api.call("POST", f"/zones/{zone_id}/dns_records", json={
                        "type": "CNAME", "name": hostname, "content": self.target, "proxied": True,
                        "comment": MANAGED_COMMENT}))
                except CloudflareError as exc:
                    entry["error"] = str(exc)
                else:
                    extras[hostname] = {"zone": zone_id, "id": record.get("id")}
                    entry["state"] = "added"
                    result["added"] += 1
            found.append(entry)
        # A record WebManager added for a rule that's gone: remove it again
        # (only while it still points at this tunnel). One a site now uses is
        # looked after with that site's route instead.
        for hostname, item in list(extras.items()):
            if hold or (hostname in ours and hostname not in wanted):
                continue
            if hostname in wanted:
                extras.pop(hostname, None)
                continue
            records = self.dns.get(item.get("zone"))
            if records is None:
                continue  # its zone wasn't read: try again next time
            mine = [record for record in records if record.get("id") == item.get("id")]
            if mine and _name(mine[0].get("content")) == self.target:
                try:
                    self.api.call("DELETE", f"/zones/{item['zone']}/dns_records/{item['id']}")
                except CloudflareError:
                    continue
                result["removed"] += 1
            extras.pop(hostname, None)
        if not self.dry_run and not hold:
            _set_json(database, EXTRA_RECORDS_SETTING, extras)
        for tunnel in self.other_tunnels:
            for hostname in tunnel["hosts"]:
                has = self.has_record(hostname)
                if has:
                    continue
                found.append({"hostname": hostname, "tunnel_id": tunnel["id"], "tunnel": tunnel["name"],
                              "ours": False, "state": "unknown" if has is None else "missing",
                              "record": f"CNAME {hostname} → {tunnel['id']}.cfargotunnel.com (proxied)"})
        return found

    # -- planning one hostname -------------------------------------------------
    def _plan(self, hostname: str, info: dict, row, now: float) -> dict:
        zone_id, zone_name = self.zone_for(hostname)
        plan = {
            "hostname": hostname, "info": info, "row": row, "zone_id": zone_id, "zone_name": zone_name,
            "kind": "tunnel_dns" if zone_id or info["dashboard"] else "saas",
            "backoff": row is not None and row["status"] == "error" and row["next_attempt_at"] > now,
            "rule": True, "dns_ok": False, "dns_record_id": None, "dns_made": 0, "dns_action": None,
            "blocker": None, "problem": None, "failed": None, "custom": None, "custom_action": None,
            "custom_hostname_id": None, "cap": False, "dns_needed": [], "elsewhere": None,
        }
        if plan["kind"] != "tunnel_dns":
            return plan
        if not zone_id:
            plan["problem"] = (f"The API token can't see a Cloudflare zone for {hostname}, so WebManager can't make "
                               "its DNS record. Give the token access to that zone, or add the record yourself.")
            return plan
        if zone_id in self.dns_errors:
            plan["problem"] = f"DNS records for {zone_name} couldn't be read: {self.dns_errors[zone_id]}"
            return plan
        found = self.records(zone_id, hostname)
        mine = row["dns_record_id"] if row is not None and row["kind"] == "tunnel_dns" else None
        for record in found:
            if record.get("type") == "CNAME" and _name(record.get("content")) == self.target and record.get("proxied"):
                plan["dns_ok"] = True
                plan["dns_record_id"] = record.get("id")
                plan["dns_made"] = row["dns_made"] if row is not None and mine == record.get("id") else 0
                return plan
        # A proxied CNAME to another of the account's tunnels that routes the
        # name (or is managed locally, so its routes can't be read): the
        # person routes it there. WebManager leaves the record alone and
        # needs no route of its own in this tunnel.
        others = {f"{tunnel['id']}.cfargotunnel.com": tunnel for tunnel in self.other_tunnels if tunnel.get("id")}
        for record in found:
            tunnel = others.get(_name(record.get("content"))) if record.get("type") == "CNAME" else None
            if tunnel and record.get("proxied") and (tunnel["local"] or hostname in tunnel["hosts"]):
                plan.update(elsewhere=tunnel["name"], rule=False, dns_ok=True)
                return plan
        blockers = [record for record in found if record.get("type") in BLOCKING_TYPES
                    or (record.get("type") == "NS" and hostname != zone_name)]
        ours = {self.target} | self.webmanager_targets()
        replaceable = [record for record in blockers
                       if record.get("type") == "CNAME" and _name(record.get("content")) in ours]
        if blockers and len(blockers) == 1 and replaceable:
            plan["dns_action"] = ("replace", replaceable[0])
        elif blockers:
            plan["blocker"] = blockers[0]
            shown = ", ".join(_record_text(record) for record in blockers[:3])
            plan["problem"] = (f"{hostname} already has a DNS record WebManager won't replace ({shown}). Delete it, "
                               f"or change it to a proxied CNAME to {self.target}.")
        else:
            plan["dns_action"] = ("create", None)
        return plan

    def _plan_custom(self, plans: dict, rows: dict, now: float):
        saas = [plan for plan in plans.values() if plan["kind"] == "saas"]
        if not saas:
            return
        if self.custom is None:
            for plan in saas:
                plan["problem"] = f"Custom hostnames couldn't be read: {self.custom_error}"
            return
        in_use = sum(1 for plan in saas if plan["hostname"] in self.custom)
        cap = self.values["max_custom_hostnames"]
        for plan in saas:
            existing = self.custom.get(plan["hostname"])
            if existing is not None:
                plan["custom"] = existing
                plan["custom_hostname_id"] = existing.get("id")
            elif in_use >= cap:
                plan["cap"] = True
                plan["rule"] = False
            else:
                plan["custom_action"] = "create"
                in_use += 1

    # -- applying ----------------------------------------------------------------
    def _apply_dns(self, plan: dict, result: dict):
        action = plan["dns_action"]
        if not action or plan["backoff"]:
            return
        zone_id, hostname = plan["zone_id"], plan["hostname"]
        body = {"type": "CNAME", "name": hostname, "content": self.target, "proxied": True,
                "comment": MANAGED_COMMENT}
        try:
            if action[0] == "create":
                record = _mapping(self.api.call("POST", f"/zones/{zone_id}/dns_records", json=body))
                plan["dns_made"] = 1
            else:
                record = _mapping(self.api.call("PATCH", f"/zones/{zone_id}/dns_records/{action[1].get('id')}",
                                                json=body))
                record = {"id": action[1].get("id"), **record}
                plan["dns_made"] = 0
        except CloudflareError as exc:
            plan["failed"] = f"DNS: {exc}"
            return
        plan["dns_ok"] = True
        plan["dns_record_id"] = record.get("id")
        plan["dns_action"] = None
        result["added"] += 1

    def _apply_custom(self, plan: dict, result: dict):
        row = plan["row"]
        if plan["kind"] == "tunnel_dns" and row is not None and row["kind"] == "saas" and row["custom_hostname_id"]:
            # Its zone is in the account now: the custom hostname isn't needed.
            if self.custom is None or row["custom_hostname_id"] in {
                    item.get("id") for item in self.custom.values()}:
                try:
                    self.api.call("DELETE", f"/zones/{self.values['zone_id']}/custom_hostnames/"
                                            f"{row['custom_hostname_id']}")
                except CloudflareError:
                    pass
        if plan["custom_action"] != "create" or plan["backoff"]:
            return
        try:
            created = _mapping(self.api.call("POST", f"/zones/{self.values['zone_id']}/custom_hostnames", json={
                "hostname": plan["hostname"], "ssl": {"method": "http", "type": "dv"},
            }))
        except CloudflareError as exc:
            plan["failed"] = str(exc)
            return
        plan["custom"] = created
        plan["custom_hostname_id"] = created.get("id")
        plan["custom_action"] = None
        result["added"] += 1

    def _remove_records(self, row, result: dict) -> bool:
        """Delete the record or custom hostname WebManager made or adopted for
        a route no longer wanted. Returns whether the row may be forgotten."""
        try:
            if row["kind"] == "tunnel_dns" and row["dns_record_id"] and row["zone_id"] \
                    and (not row["dashboard"] or row["dns_made"]):
                if row["zone_id"] in self.dns_errors:
                    return False
                if any(record.get("id") == row["dns_record_id"] for record in self.dns.get(row["zone_id"], [])):
                    self.api.call("DELETE", f"/zones/{row['zone_id']}/dns_records/{row['dns_record_id']}")
            if row["kind"] == "saas" and row["custom_hostname_id"]:
                ids = None if self.custom is None else {item.get("id") for item in self.custom.values()}
                if ids is None or row["custom_hostname_id"] in ids:
                    self.api.call("DELETE", f"/zones/{self.values['zone_id']}/custom_hostnames/"
                                            f"{row['custom_hostname_id']}")
        except CloudflareError as exc:
            if "not found" not in str(exc).lower():
                self._failed_row(row, exc)
                result["errors"] += 1
                return False
        return True

    def _finish(self, plan: dict, tunnel_error: str | None, held: bool, local: bool):
        """The hostname's status and error after this sync."""
        row = plan["row"]
        plan["fail"] = False
        plan["keep_backoff"] = False
        error = None
        if plan["kind"] == "tunnel_dns":
            if plan["failed"]:
                status, error, plan["fail"] = "error", plan["failed"], True
            elif plan["problem"]:
                status, error = "error", plan["problem"]
            elif plan["backoff"] and not plan["dns_ok"]:
                status, error, plan["keep_backoff"] = "error", row["last_error"], True
            elif tunnel_error:
                status, error, plan["fail"] = "error", tunnel_error, True
            elif plan["rule_ok"] and plan["dns_ok"]:
                status = "live"
            else:
                status = "waiting"
        else:
            if plan["cap"]:
                status = "waiting_cap"
                error = (f"WebManager's limit of {self.values['max_custom_hostnames']} custom hostnames is "
                         "reached, so this address can't go live yet.")
            elif plan["failed"]:
                status, error, plan["fail"] = "error", plan["failed"], True
            elif plan["problem"]:
                status, error = "error", plan["problem"]
            elif plan["custom"] is None:
                if plan["backoff"]:
                    status, error, plan["keep_backoff"] = "error", row["last_error"], True
                else:
                    status = "waiting"
            else:
                status, plan["dns_needed"], error = self.custom_hostname_state(plan["hostname"], plan["custom"])
                if tunnel_error:
                    status, error, plan["fail"] = "error", tunnel_error, True
                elif status == "live" and not plan["rule_ok"]:
                    status = "waiting"
        if status == "waiting" and local and not plan["rule_ok"]:
            error = ("The tunnel is managed locally (a config file), so WebManager can't add its route. "
                     "See Routes you must add yourself.")
        plan["status"] = status
        plan["error"] = error

    def _store(self, plan: dict):
        """Insert or update the hostname's row (only when something changed)."""
        database = self.database
        row = plan["row"]
        hostname, info = plan["hostname"], plan["info"]
        values = {
            "domain_id": info["domain_id"], "kind": plan["kind"], "zone_id": plan["zone_id"],
            "custom_hostname_id": plan["custom_hostname_id"] if plan["kind"] == "saas" else None,
            "dns_record_id": plan["dns_record_id"] if plan["kind"] == "tunnel_dns" else None,
            "dns_made": plan["dns_made"] if plan["kind"] == "tunnel_dns" and plan["dns_record_id"] else 0,
            "ingress_added": plan["ingress_added"], "rule_made": plan["rule_made"],
            "dashboard": 1 if info["dashboard"] else 0, "service": plan["service"],
            "rule_ok": 1 if plan["rule_ok"] else 0, "dns_ok": 1 if self._dns_exists(plan) else 0,
            "status": plan["status"], "last_error": scrub(plan["error"], 500) if plan["error"] else None,
            "dns_needed": json.dumps(plan["dns_needed"] or []),
        }
        if plan["kind"] == "tunnel_dns" and not plan["dns_record_id"] and row is not None \
                and row["kind"] == "tunnel_dns" and plan["problem"] and row["dns_record_id"] \
                and plan["zone_id"] in self.dns_errors:
            # DNS couldn't be read: keep what WebManager knew.
            values["dns_record_id"], values["dns_made"] = row["dns_record_id"], row["dns_made"]
        if plan["fail"]:
            attempts = (row["attempts"] if row is not None else 0) + 1
            delay = min(RETRY_FIRST_SECONDS * (2 ** (attempts - 1)), RETRY_MAX_SECONDS)
            values["attempts"], values["next_attempt_at"] = attempts, time.time() + delay
        elif plan["keep_backoff"] and row is not None:
            values["attempts"], values["next_attempt_at"] = row["attempts"], row["next_attempt_at"]
        else:
            values["attempts"], values["next_attempt_at"] = 0, 0
        if row is None:
            columns = ", ".join(["hostname", *values])
            marks = ", ".join("?" for _ in range(len(values) + 1))
            database.execute(f"INSERT INTO cloudflare_routes ({columns}) VALUES ({marks})",
                             (hostname, *values.values()))
            return
        if all(row[key] == value for key, value in values.items()):
            return
        assignments = ", ".join(f"{key} = ?" for key in values)
        database.execute(f"UPDATE cloudflare_routes SET {assignments}, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                         (*values.values(), row["id"]))

    def _dns_exists(self, plan: dict) -> bool:
        if plan["kind"] == "saas":
            return plan["custom"] is not None
        return bool(plan["dns_ok"])

    def _failed_row(self, row, exc):
        delay = min(RETRY_FIRST_SECONDS * (2 ** int(row["attempts"] or 0)), RETRY_MAX_SECONDS)
        self.database.execute(
            "UPDATE cloudflare_routes SET status = 'error', last_error = ?, attempts = attempts + 1, "
            "next_attempt_at = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (scrub(str(exc), 500), time.time() + delay, row["id"]),
        )

    def _fail_all(self, wanted: dict, rows: dict, exc):
        """Cloudflare couldn't be read at all: every wanted route waits and
        retries later."""
        for hostname, info in wanted.items():
            row = rows.get(hostname)
            if row is None:
                self.database.execute(
                    "INSERT INTO cloudflare_routes (hostname, domain_id, kind, dashboard, status) "
                    "VALUES (?, ?, 'saas', ?, 'error')", (hostname, info["domain_id"], 1 if info["dashboard"] else 0))
                row = self.database.execute("SELECT * FROM cloudflare_routes WHERE hostname = ?",
                                            (hostname,)).fetchone()
            if row["status"] == "error" and row["next_attempt_at"] > time.time():
                continue
            self._failed_row(row, exc)

    # -- the routes report ---------------------------------------------------
    def build_report(self, plans, wanted, skipped, final_rules, conflict, local, no_dns=()) -> dict:
        service = self.values["service"]
        managed = []
        for hostname, plan in sorted(plans.items()):
            warning = None
            if plan["kind"] == "tunnel_dns":
                if plan["elsewhere"]:
                    dns = f"DNS record: yes (proxied CNAME to tunnel {plan['elsewhere']}, which routes it)"
                elif plan["dns_ok"]:
                    dns = f"DNS record: yes (proxied CNAME to the tunnel{', made by WebManager' if plan['dns_made'] else ''})"
                elif plan["blocker"]:
                    dns = f"DNS record: no ({_record_text(plan['blocker'])} is in the way)"
                else:
                    dns = "DNS record: no"
                where = f"Your account (zone {plan['zone_name']})" if plan["zone_name"] else "Zone not visible to the token"
                if plan["zone_name"] and hostname.count(".") - plan["zone_name"].count(".") >= 2:
                    warning = (f"Cloudflare's free certificate covers {plan['zone_name']} and *.{plan['zone_name']} "
                               f"only, so https://{hostname} needs an Advanced Certificate (or Total TLS) for "
                               "browsers to accept it.")
            else:
                custom = plan["custom"]
                dns = (f"Custom hostname: {custom.get('status') or 'pending'}" if custom is not None
                       else "Custom hostname: none yet")
                where = "Someone else's DNS (Cloudflare for SaaS)"
            managed.append({
                "hostname": hostname, "status": plan["status"],
                "label": REPORT_LABELS.get(plan["status"], plan["status"]), "error": plan["error"],
                "service": plan["service"] or service, "dns": dns, "where": where,
                "dashboard": bool(plan["info"]["dashboard"]), "role": plan["info"].get("role", "site"),
                "rule": plan["rule_ok"], "warning": warning,
            })

        live = {hostname for hostname, plan in plans.items() if plan["status"] == "live"}
        ours = {hostname for hostname, plan in plans.items() if plan["rule_ok"] and plan["ingress_added"]}
        exact = {_host(rule) for rule in final_rules
                 if _host(rule) and not _host(rule).startswith("*") and not rule.get("path")}
        all_exact = exact | {host for tunnel in self.other_tunnels for host in tunnel["hosts"]}
        no_record = {item["hostname"] for item in no_dns if item["state"] != "added"}
        wildcard_records = self._judge_wildcard_records(plans, wanted, all_exact, no_record)
        records_by_name = {item["hostname"]: item for item in wildcard_records}
        others = []
        for rule in final_rules:
            if _is_catch_all(rule):
                continue
            host = _host(rule)
            if host in ours and not rule.get("path") and rule is next(
                    (item for item in final_rules if _host(item) == host and not item.get("path")), None):
                continue
            entry = self._judge(rule, plans, live, wanted, exact)
            if host.startswith("*.") and host in records_by_name:
                entry["wildcard_dns"] = records_by_name[host]["summary"]
            others.append(entry)

        manual = []
        for hostname, plan in sorted(plans.items()):
            info = plan["info"]
            route = None if plan["rule_ok"] else f"{hostname} → {service}"
            if plan["kind"] == "tunnel_dns" and (plan["blocker"] or not plan["zone_id"] or local):
                dns = f"CNAME {hostname} → {self.target} (proxied)"
                if plan["blocker"]:
                    dns += f", replacing the {_record_text(plan['blocker'])}"
                elif plan["dns_ok"]:
                    dns = None
                manual.append({"hostname": hostname, "service": service, "route": route, "dns": dns,
                               "why": plan["error"] or "The tunnel is managed locally."})
            elif plan["kind"] == "saas" and plan["status"] == "needs_dns" and (info["shared"] or info["dashboard"]):
                records = [f"{record['type']} {record['name']} → {record['value']}" for record in plan["dns_needed"]]
                manual.append({"hostname": hostname, "service": service, "route": route,
                               "dns": "; ".join(records) or None,
                               "why": plan["error"] or "Its zone isn't one the token can see, so it's served as a "
                                                       "Cloudflare for SaaS custom hostname."})
            elif local and not plan["rule_ok"]:
                manual.append({"hostname": hostname, "service": service, "route": route, "dns": None,
                               "why": "The tunnel is managed locally."})
        for item in no_dns:
            if item["state"] == "added":
                continue
            manual.append({"hostname": item["hostname"], "service": None, "route": None, "dns": item["record"],
                           "tunnel_id": item["tunnel_id"],
                           "can_add": item["state"] == "missing" and not item["ours"],
                           "why": (f"An exact route in {'this' if item['ours'] else 'the'} tunnel "
                                   f"{'' if item['ours'] else item['tunnel'] + ' '}has no DNS record, so without a "
                                   "wildcard nobody can reach it."
                                   + (" The token can't read its zone." if item["state"] == "unknown" else "")
                                   + (f" Adding it failed: {item['error']}" if item.get("error") else ""))})

        verdicts = [item["verdict"] for item in others] + [item["verdict"] for item in wildcard_records
                                                            if item["hostname"] not in {o["hostname"] for o in others}]
        return {
            "at": _now_text(), "source": "test" if self.dry_run else "sync", "service": service,
            "target": self.target, "paused": conflict, "local": local,
            "managed": managed, "others": others, "manual": manual, "not_routed": skipped,
            "no_dns": list(no_dns), "wildcard_records": wildcard_records,
            "tunnels": [{"id": tunnel["id"], "name": tunnel["name"], "local": tunnel["local"],
                         "hosts": len(tunnel["hosts"]), "error": tunnel["error"]} for tunnel in self.other_tunnels],
            "counts": {
                "managed": len(managed), "live": len(live), "others": len(others),
                "not_needed": verdicts.count("not_needed"), "keep": verdicts.count("keep"),
                "unknown": verdicts.count("unknown"), "manual": len(manual),
                "no_dns": sum(item["state"] != "added" for item in no_dns),
                "wildcards": sum(1 for item in others if item["hostname"].startswith("*."))
                + sum(1 for item in wildcard_records if item["hostname"] not in {o["hostname"] for o in others}),
            },
        }

    def _covered(self, domain: str, names) -> list[str]:
        return sorted(name for name in names if name.endswith(f".{domain}"))

    def _judge_wildcard_records(self, plans, wanted, all_exact, no_record) -> list[dict]:
        """Each *.domain DNS record in the zones read: still needed while a
        name under it (a WebManager address, or an exact route in any tunnel)
        has no record of its own."""
        found = []
        for zone_id, records in sorted(self.dns.items()):
            for record in records:
                name = _name(record.get("name"))
                if not name.startswith("*."):
                    continue
                domain = name[2:]
                waiting = [host for host, plan in plans.items() if host.endswith(f".{domain}")
                           and plan["kind"] == "tunnel_dns" and not plan["dns_ok"]]
                relies = sorted(set(waiting) | set(self._covered(domain, no_record)))
                entry = {"hostname": name, "record": _record_text(record), "names": relies,
                         "verdict": "keep" if relies else "not_needed"}
                entry["summary"] = (
                    f"The {name} DNS record is still needed by: {', '.join(relies[:10])}"
                    + (f" and {len(relies) - 10} more" if len(relies) > 10 else "")
                    + " (no record of their own)." if relies else
                    f"The {name} DNS record isn't needed: every WebManager address and every tunnel route under "
                    f"{domain} has its own record.")
                found.append(entry)
        return found

    def _judge(self, rule, plans, live, wanted, exact) -> dict:
        """Whether one of the person's own tunnel rules is still needed."""
        host = _host(rule)
        entry = {"hostname": host or "(any hostname)", "path": rule.get("path") or None,
                 "service": rule.get("service"), "verdict": "keep", "reason": "", "names": [], "wildcard_dns": None}
        if not host:
            entry["reason"] = "A rule for a path on every hostname; WebManager doesn't make these."
            return entry
        if rule.get("path"):
            entry["reason"] = f"Only for paths matching {rule.get('path')}; WebManager doesn't make path rules."
            return entry
        if not host.startswith("*."):
            if host in wanted:
                if plans[host]["elsewhere"]:
                    entry.update(verdict="not_needed", reason=f"{host}'s DNS record points at tunnel "
                                                              f"{plans[host]['elsewhere']}, so this route is never used.")
                elif host in self._kept:
                    entry.update(reason=f"Sends {host} straight to that replica; WebManager leaves it as it is.")
                elif plans[host]["rule_ok"] and plans[host]["ingress_added"]:
                    entry.update(verdict="not_needed", reason=f"WebManager's own route for {host} comes first, so "
                                                              "this one is never used.")
                else:
                    entry.update(verdict="adopt", reason=f"WebManager manages {host} and takes this route over at "
                                                         "the next sync that can change the tunnel.")
                return entry
            entry.update(reason=f"Carries {host}, which isn't a WebManager address.", names=[host])
            return entry
        domain = host[2:]
        zone_id, zone_name = self.zone_for(domain)
        # WebManager addresses under it that don't have their own route yet.
        waiting = [name for name, plan in plans.items() if _wildcard_covers(host, name) and not plan["rule_ok"]]
        if not zone_id or zone_id in self.dns_errors:
            reason = (f"The API token can't read the zone for {domain}" if not zone_id
                      else f"{zone_name}'s DNS records couldn't be read ({self.dns_errors[zone_id]})")
            entry.update(verdict="unknown", names=waiting,
                         reason=reason + ", so WebManager can't see which names rely on this route.")
            return entry
        # Names whose DNS points at this tunnel but that have no exact route.
        pointed = {_name(record.get("name")) for record in self.dns.get(zone_id, [])
                   if _name(record.get("name")).endswith(f".{domain}")
                   and not _name(record.get("name")).startswith("*.") and self.uses_tunnel(record)}
        relies = sorted({name for name in pointed if name not in exact} | set(waiting))
        if not relies:
            entry.update(verdict="not_needed", reason=(
                f"Every name under {domain} that uses the tunnel has its own exact route and DNS record "
                f"({len(pointed)} name{'' if len(pointed) == 1 else 's'})."))
        else:
            entry.update(reason=f"These names under {domain} rely on it: they have no exact route of their own.",
                         names=relies)
        return entry


# ---------------------------------------------------------------------------
# Test (read only)
# ---------------------------------------------------------------------------
def test(database) -> list[tuple[str, str]]:
    """[(level, message)]: can the token read the tunnel and the zone, is the
    tunnel managed from the dashboard, is Cloudflare for SaaS set up, does the
    Service setting match the tunnel's other routes, which domains count as
    this account's. Also writes the routes report (changing nothing in
    Cloudflare)."""
    values = settings(database)
    api = client(database)
    if api is None or not enabled(database):
        return [("error", "Save the token, account, tunnel and zone first.")]
    results = []
    try:
        tunnel = tunnel_info(database, api, refresh=True)
        if tunnel.get("error"):
            raise CloudflareError(tunnel["error"])
        if tunnel.get("local"):
            results.append(("error", f"The tunnel {tunnel.get('name') or ''} is managed locally (a config file on "
                                     "the server running cloudflared), so WebManager can't change its routes. "
                                     "Migrate it to the dashboard (Networking → Tunnels → the tunnel → Migrate)."))
        else:
            results.append(("ok", f"The token can read the tunnel {tunnel.get('name') or ''}, which is managed from "
                                  "the dashboard."))
    except CloudflareError as exc:
        results.append(("error", f"Tunnel: {exc}"))
    try:
        zone = _mapping(api.call("GET", f"/zones/{values['zone_id']}"))
        results.append(("ok", f"The token can read the zone {zone.get('name') or ''}."))
    except CloudflareError as exc:
        results.append(("error", f"Zone: {exc}"))
        return results
    fallback = fallback_origin(database, api, refresh=True)
    if fallback.get("error"):
        results.append(("warning", f"Cloudflare for SaaS isn't set up on this zone ({fallback['error']})."))
    elif fallback.get("origin") and fallback.get("status") == "active":
        results.append(("ok", f"Cloudflare for SaaS is set up (fallback origin {fallback['origin']}). Other "
                              f"people's domains CNAME to {fallback['origin']}."))
    else:
        results.append(("warning", "Cloudflare for SaaS has no active fallback origin on this zone yet, so "
                                   "domains in other people's Cloudflare accounts or DNS can't be routed. "
                                   "SSL/TLS → Custom Hostnames → add a fallback origin (a proxied record "
                                   "pointing at the tunnel)."))
    syncer = Syncer(database, api, dry_run=True)
    try:
        outcome = syncer.run()
    except CloudflareError as exc:
        results.append(("error", f"The routes couldn't be read: {exc}"))
        return results
    results.extend(_service_check(database, syncer))
    results.extend(_token_scope(database, syncer))
    made = outcome["report"]
    counts = made["counts"]
    for item in made["no_dns"]:
        if item["state"] == "added":
            continue
        where = "this tunnel" if item["ours"] else f"the tunnel {item['tunnel']}"
        results.append(("warning", f"{item['hostname']} has a route in {where} but no DNS record, so it can't be "
                                   f"reached without a wildcard. "
                                   + ("WebManager adds it at the next sync." if item["ours"] and item["state"] == "missing"
                                      else f"Add: {item['record']}" + (" (there's a button for it in the routes "
                                                                       "report)." if item["state"] == "missing"
                                                                       else "; the token can't read its zone."))))
    results.append(("ok" if not made["manual"] and counts["live"] == counts["managed"] else "warning",
                    f"Routes report: WebManager manages {counts['managed']} address(es), {counts['live']} Live; "
                    f"{counts['others']} other route(s) in the tunnel; wildcards: {counts['not_needed']} not "
                    f"needed, {counts['keep']} to keep, {counts['unknown']} can't tell; {counts['manual']} you must "
                    "add yourself. The full report is under System → Settings → Cloudflare."))
    return results


def add_tunnel_record(database, tunnel_id: str, hostname: str) -> tuple[bool, str]:
    """Add a proxied CNAME to <tunnel_id>.cfargotunnel.com for an exact route
    in one of the account's tunnels that has no DNS record. Read again first:
    only a hostname that really is an exact route in that tunnel, in a zone
    the token can see, with no A, AAAA or CNAME record yet."""
    api = client(database)
    if api is None or not enabled(database):
        return False, "Set up Cloudflare first."
    tunnel_id = (tunnel_id or "").strip().lower()
    hostname = _name(hostname)
    if not _TUNNEL_RE.fullmatch(tunnel_id) or not hostname or hostname.startswith("*"):
        return False, "That isn't a tunnel route."
    account = settings(database)["account_id"]
    try:
        config = _mapping(_mapping(api.call("GET", f"/accounts/{account}/cfd_tunnel/{tunnel_id}/configurations"))
                          .get("config"))
        hosts = {_host(rule) for rule in (config.get("ingress") or [])
                 if isinstance(rule, dict) and not rule.get("path")}
        if hostname not in hosts:
            return False, f"{hostname} isn't a route in that tunnel (any more)."
        zones = {_name(zone.get("name")): str(zone.get("id")) for zone in
                 api.pages("/zones", {"account.id": account}, per_page=50) if zone.get("name")}
        zone_id, zone_name = zone_of(zones, hostname)
        if not zone_id:
            return False, f"The API token can't see a zone for {hostname}."
        existing = [record for record in api.pages(f"/zones/{zone_id}/dns_records", {"name": hostname},
                                                   per_page=100) if _name(record.get("name")) == hostname]
        if any(record.get("type") in BLOCKING_TYPES for record in existing):
            return False, f"{hostname} already has a DNS record."
        api.call("POST", f"/zones/{zone_id}/dns_records", json={
            "type": "CNAME", "name": hostname, "content": f"{tunnel_id}.cfargotunnel.com", "proxied": True,
            "comment": "Added from WebManager"})
    except CloudflareError as exc:
        return False, str(exc)
    return True, f"Added a proxied CNAME for {hostname} in zone {zone_name}."


def _service_check(database, syncer: Syncer) -> list[tuple[str, str]]:
    from .domains import dashboard_hostnames

    names = {_name(row["name"]) for row in database.execute(
        "SELECT name FROM domains WHERE owner_user_id IS NULL OR verified_at IS NOT NULL").fetchall()}
    names |= {_name(name) for name in dashboard_hostnames(database)}
    owned = {row["hostname"].lower() for row in database.execute(
        "SELECT hostname FROM cloudflare_routes WHERE ingress_added = 1").fetchall()}
    seen = Counter()
    for rule in syncer.rules:
        host = _host(rule)
        if not host or host in owned or rule.get("path"):
            continue
        value = _service(rule.get("service"))
        if not value.startswith(("http://", "https://")):
            continue
        bare = host[2:] if host.startswith("*.") else host
        if any(_under(bare, name) or _under(name, bare) for name in names):
            seen[value] += 1
    setting = syncer.values["service"]
    if not seen:
        return [("ok", f"The Service setting is {setting}; the tunnel has no other routes for WebManager's domains "
                       "to compare it with.")]
    common = seen.most_common(1)[0][0]
    if _service(setting) in seen:
        return [("ok", f"The Service setting ({setting}) matches your other tunnel routes for WebManager's domains.")]
    return [("warning", f"Your other tunnel routes for WebManager's domains use {common}, but the Service setting "
                        f"is {setting}. Service is WebManager's address as seen from the machine running cloudflared; "
                        f"if {common} works for those routes, set Service to {common}. Until they agree, WebManager "
                        "doesn't change the tunnel or DNS.")]


def _token_scope(database, syncer: Syncer) -> list[tuple[str, str]]:
    from .domains import dashboard_hostnames

    mine, saas, unseen = [], [], []
    rows = database.execute("SELECT name, owner_user_id FROM domains "
                            "WHERE owner_user_id IS NULL OR verified_at IS NOT NULL ORDER BY name").fetchall()
    entries = [(_name(row["name"]), row["owner_user_id"] is None) for row in rows]
    entries += [(_name(name), True) for name in sorted(dashboard_hostnames(database))]
    for name, admins in entries:
        _, zone_name = syncer.zone_for(name)
        if zone_name:
            mine.append(f"{name} (zone {zone_name})")
        else:
            saas.append(name)
            if admins:
                unseen.append(name)
    results = []
    if mine:
        results.append(("ok", "Treated as your Cloudflare account (WebManager makes their DNS records): "
                              + ", ".join(mine) + "."))
    if saas:
        results.append(("ok", "Treated as other people's (Cloudflare for SaaS custom hostnames): "
                              + ", ".join(saas) + "."))
    if unseen:
        results.append(("warning", "The API token can't see a zone for " + ", ".join(unseen) + ". If they're in "
                                   "your Cloudflare account, give the token access to those zones (Zone → Zone → "
                                   "Read and Zone → DNS → Edit) so WebManager makes their DNS records instead of "
                                   "custom hostnames."))
    return results


def sync(app) -> dict | None:
    """One sync, on the primary only, when the feature is on. Never raises."""
    manager = app.extensions.get("replication_manager")
    if manager is not None and manager.is_replica:
        return None
    with app.app_context():
        database = get_db()
        if not enabled(database):
            return None
        api = client(database)
        try:
            return Syncer(database, api).run()
        except CloudflareError as exc:
            app.logger.warning("Cloudflare sync failed: %s", exc)
            return {"error": str(exc)}
        except Exception:  # noqa: BLE001 - the worker must keep going
            database.rollback()
            app.logger.exception("Cloudflare sync failed")
            return {"error": "unexpected"}


class Worker:
    """Syncs every minute, and soon after request() (a site, alias or
    domain changed). Saving a site only wakes it; it never waits."""

    def __init__(self, app):
        self.app = app
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="webmanager-cloudflare", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def request(self):
        self._wake.set()

    def run_once(self):
        with self._lock:
            return sync(self.app)

    def _run(self):
        # First sync soon after starting, then every minute and soon after
        # any change (a new site, address, domain, dashboard address or replica).
        first = True
        while not self._stop.is_set():
            self._wake.wait(5 if first else SYNC_SECONDS)
            first = False
            self._wake.clear()
            if self._stop.is_set():
                break
            time.sleep(2)  # let a burst of changes settle
            try:
                self.run_once()
            except Exception:  # noqa: BLE001 - one bad round (a locked database) must not end the thread
                self.app.logger.exception("Cloudflare sync failed; trying again next round")


def request_sync(app=None):
    """Ask the worker to sync soon (a site, alias or domain changed). Returns
    at once; does nothing when the worker isn't running."""
    app = app or current_app._get_current_object()
    worker = app.extensions.get("cloudflare_worker")
    if worker is not None:
        worker.request()
