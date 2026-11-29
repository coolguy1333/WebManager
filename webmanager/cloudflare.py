"""Routing domains through a Cloudflare Tunnel automatically.

Off until a super admin fills in System > Settings > Cloudflare (API token,
account, tunnel, the zone the dashboard address lives in, and the service the
tunnel sends traffic to). Then, for every hostname a site or alias actually
uses on a verified own domain or a shared domain:

- If the domain's zone is in the same Cloudflare account: a tunnel ingress
  rule for the hostname and a proxied CNAME to <tunnel>.cfargotunnel.com in
  that zone (unless an identical record is already there). A CNAME from one
  account to a proxied hostname in another is refused by Cloudflare (error
  1014), so:
- Otherwise: a Cloudflare for SaaS custom hostname on the dashboard's zone
  (HTTP certificate validation) and an ingress rule; the person keeps the CNAME
  to the dashboard address they were told to add. Custom hostnames can't be
  wildcards outside Enterprise and cost money after the first 100, so there's
  one per hostname in use and a cap ("Most custom hostnames", 100).

The tunnel's configuration is replaced as a whole by the API, so it is always
read first, only WebManager's own rules change, every other rule is kept in
order and the catch-all stays last. Every route WebManager made is recorded in
cloudflare_routes (replicas get it with the database) and only those are ever
removed. Only the primary talks to Cloudflare, from a background worker with
retries; saving a site never waits for it. The token is stored encrypted and
never shown or logged; Cloudflare's messages are scrubbed before they're saved.
"""

import base64
import hashlib
import json
import re
import threading
import time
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
DEFAULT_SERVICE = "http://localhost:80"
DEFAULT_CAP = 100
SYNC_SECONDS = 60
RETRY_FIRST_SECONDS = 60
RETRY_MAX_SECONDS = 3600
CATCH_ALL = {"service": "http_status:404"}

STATUS_LABELS = {
    "live": "Live",
    "waiting": "Waiting for Cloudflare",
    "needs_dns": "Needs your DNS change",
    "error": "Error",
    "waiting_cap": "Can't go live yet",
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


class CloudflareError(RuntimeError):
    pass


def ensure_tables(database):
    database.executescript(SCHEMA)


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
        for key in (TOKEN_SETTING, ACCOUNT_SETTING, TUNNEL_SETTING, ZONE_SETTING, SERVICE_SETTING, CAP_SETTING):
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
        raise ValueError("The service looks like http://localhost:80.")
    try:
        cap = int((form.get("max_custom_hostnames") or str(DEFAULT_CAP)).strip())
    except ValueError:
        raise ValueError("Most custom hostnames must be a number.") from None
    if not 0 <= cap <= 50000:
        raise ValueError("Most custom hostnames must be between 0 and 50000.")
    set_setting(database, ACCOUNT_SETTING, account.lower())
    set_setting(database, TUNNEL_SETTING, tunnel)
    set_setting(database, ZONE_SETTING, zone)
    set_setting(database, SERVICE_SETTING, service.rstrip("/"))
    set_setting(database, CAP_SETTING, str(cap))
    if token:
        set_setting(database, TOKEN_SETTING, _fernet().encrypt(token.encode()).decode("ascii"))
    return True


# ---------------------------------------------------------------------------
# The API
# ---------------------------------------------------------------------------
class Client:
    def __init__(self, token: str):
        self._token = token

    def _clean(self, text) -> str:
        return scrub(text, 300, hide=(self._token,)) or ""

    def call(self, method: str, path: str, **kwargs):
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
        return data.get("result") if isinstance(data, dict) else None


def client(database) -> Client | None:
    token = _token(database)
    return Client(token) if token else None


def tunnel_target(database) -> str:
    return f"{settings(database)['tunnel_id']}.cfargotunnel.com"


def test(database) -> list[tuple[str, str]]:
    """[(level, message)]: can the token read the tunnel and the zone, is the
    tunnel managed from the dashboard, is Cloudflare for SaaS set up."""
    values = settings(database)
    api = client(database)
    if api is None or not enabled(database):
        return [("error", "Save the token, account, tunnel and zone first.")]
    results = []
    try:
        tunnel = _mapping(api.call("GET", f"/accounts/{values['account_id']}/cfd_tunnel/{values['tunnel_id']}"))
        if tunnel.get("remote_config") is False or tunnel.get("config_src") == "local":
            results.append(("error", f"The tunnel {tunnel.get('name') or ''} is managed locally (a config file on "
                                     "the server running cloudflared), so WebManager can't change its routes. "
                                     "Migrate it to the dashboard (Networking → Tunnels → the tunnel → Migrate)."))
        else:
            results.append(("ok", f"The token can read the tunnel {tunnel.get('name') or ''}, which is managed from "
                                  "the dashboard."))
        api.call("GET", f"/accounts/{values['account_id']}/cfd_tunnel/{values['tunnel_id']}/configurations")
    except CloudflareError as exc:
        results.append(("error", f"Tunnel: {exc}"))
    try:
        zone = _mapping(api.call("GET", f"/zones/{values['zone_id']}"))
        results.append(("ok", f"The token can read the zone {zone.get('name') or ''}."))
    except CloudflareError as exc:
        results.append(("error", f"Zone: {exc}"))
        return results
    try:
        fallback = _mapping(api.call("GET", f"/zones/{values['zone_id']}/custom_hostnames/fallback_origin"))
        if fallback.get("origin") and fallback.get("status") == "active":
            results.append(("ok", f"Cloudflare for SaaS is set up (fallback origin {fallback['origin']})."))
        else:
            results.append(("warning", "Cloudflare for SaaS has no active fallback origin on this zone yet, so "
                                       "domains in other people's Cloudflare accounts or DNS can't be routed. "
                                       "SSL/TLS → Custom Hostnames → add a fallback origin (a proxied record "
                                       "pointing at the tunnel)."))
    except CloudflareError as exc:
        results.append(("warning", f"Cloudflare for SaaS isn't set up on this zone ({exc})."))
    return results


# ---------------------------------------------------------------------------
# What should be routed
# ---------------------------------------------------------------------------
def desired_hostnames(database) -> dict[str, int]:
    """{hostname: domain id} for every hostname a site or alias uses on a
    verified own domain or a shared domain (never the dashboard's)."""
    from .domains import binding_hostname, dashboard_hostnames, site_domain_bindings

    domains = {
        row["id"]: row for row in database.execute("SELECT * FROM domains").fetchall()
        if row["owner_user_id"] is None or row["verified_at"]
    }
    dashboards = set(dashboard_hostnames(database))
    wanted = {}
    for site in database.execute("SELECT * FROM sites").fetchall():
        for binding in site_domain_bindings(database, site):
            domain_id = binding.get("domain_id")
            if domain_id not in domains:
                continue
            hostname = binding_hostname(site, binding).lower().rstrip(".")
            if hostname and hostname not in dashboards:
                wanted.setdefault(hostname, domain_id)
    return wanted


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
    }


# ---------------------------------------------------------------------------
# Syncing (the primary only)
# ---------------------------------------------------------------------------
def _mapping(value) -> dict:
    """Cloudflare's result when it's an object, else {} (never crash on an
    unexpected answer)."""
    return value if isinstance(value, dict) else {}


def _now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _is_catch_all(rule) -> bool:
    return isinstance(rule, dict) and not rule.get("hostname") and not rule.get("path")


class Syncer:
    """One sync: compare what should be routed with cloudflare_routes and
    change Cloudflare to match."""

    def __init__(self, database, api: Client):
        self.database = database
        self.api = api
        self.values = settings(database)
        self.zone_cache: dict[str, str | None] = {}

    # -- zones and DNS ---------------------------------------------------------
    def zone_for(self, hostname: str) -> str | None:
        """The ID of the zone in this account that holds the hostname, or None."""
        labels = hostname.split(".")
        for start in range(len(labels) - 1):
            candidate = ".".join(labels[start:])
            if candidate.count(".") < 1:
                break
            if candidate not in self.zone_cache:
                zones = self.api.call("GET", "/zones", params={"name": candidate,
                                                               "account.id": self.values["account_id"]})
                first = zones[0] if isinstance(zones, list) and zones else None
                self.zone_cache[candidate] = first.get("id") if isinstance(first, dict) else None
            if self.zone_cache[candidate]:
                return self.zone_cache[candidate]
        return None

    def ensure_cname(self, zone_id: str, hostname: str) -> str | None:
        """A proxied CNAME to the tunnel; returns the record's ID when
        WebManager made it, None when an identical one was already there.
        Raises CloudflareError when a different record is in the way (never
        changed)."""
        target = tunnel_target(self.database)
        existing = self.api.call("GET", f"/zones/{zone_id}/dns_records", params={"name": hostname})
        existing = [record for record in existing if isinstance(record, dict)] if isinstance(existing, list) else []
        for record in existing:
            if record.get("type") == "CNAME" and str(record.get("content", "")).lower() == target \
                    and record.get("proxied"):
                return None
        if existing:
            kinds = ", ".join(sorted({str(record.get("type")) for record in existing}))
            raise CloudflareError(f"{hostname} already has a DNS record ({kinds}) that WebManager didn't make, "
                                  "so it won't change it. Remove it in Cloudflare or point it at the tunnel.")
        record = _mapping(self.api.call("POST", f"/zones/{zone_id}/dns_records", json={
            "type": "CNAME", "name": hostname, "content": target, "proxied": True,
            "comment": "Managed by WebManager",
        }))
        return record.get("id")

    # -- custom hostnames ------------------------------------------------------
    def create_custom_hostname(self, hostname: str) -> dict:
        return _mapping(self.api.call("POST", f"/zones/{self.values['zone_id']}/custom_hostnames", json={
            "hostname": hostname, "ssl": {"method": "http", "type": "dv"},
        }))

    def custom_hostname_state(self, hostname: str, result: dict) -> tuple[str, list]:
        """(status, DNS records the person must add) from Cloudflare's answer."""
        from .domains import dashboard_hostname

        if result.get("status") == "active" and (result.get("ssl") or {}).get("status") == "active":
            return "live", []
        errors = " ".join(str(error) for error in (result.get("verification_errors") or []))
        records = []
        if "cname" in errors.lower() or result.get("status") in ("pending", "moved"):
            records.append({"type": "CNAME", "name": hostname, "value": dashboard_hostname()})
            ownership = result.get("ownership_verification") or {}
            if ownership.get("name") and ownership.get("value"):
                records.append({"type": str(ownership.get("type") or "txt").upper(), "name": ownership["name"],
                                "value": ownership["value"]})
            return ("needs_dns" if errors else "waiting"), records
        return "waiting", records

    # -- the tunnel -------------------------------------------------------------
    def apply_ingress(self, add: set[str], remove: set[str]) -> set[str]:
        """Read the tunnel's configuration, drop WebManager's rules for
        ``remove``, add rules for ``add`` that aren't there yet (before the
        catch-all), keep every other rule as it is and put it back. Returns
        the hostnames whose rule WebManager added."""
        if not add and not remove:
            return set()
        path = f"/accounts/{self.values['account_id']}/cfd_tunnel/{self.values['tunnel_id']}/configurations"
        current = _mapping(self.api.call("GET", path))
        config = dict(_mapping(current.get("config")))
        rules = [rule for rule in (config.get("ingress") or []) if isinstance(rule, dict)]
        catch_all = [rule for rule in rules if _is_catch_all(rule)]
        others = [rule for rule in rules if not _is_catch_all(rule)]
        others = [rule for rule in others if str(rule.get("hostname", "")).lower() not in remove]
        present = {str(rule.get("hostname", "")).lower() for rule in others}
        added = set()
        for hostname in sorted(add):
            if hostname in present:
                continue
            others.append({"hostname": hostname, "service": self.values["service"], "originRequest": {}})
            added.add(hostname)
        config["ingress"] = others + (catch_all[-1:] or [CATCH_ALL])
        self.api.call("PUT", path, json={"config": config})
        return added

    # -- one sync ---------------------------------------------------------------
    def run(self) -> dict:
        database = self.database
        wanted = desired_hostnames(database)
        rows = {row["hostname"].lower(): row for row in database.execute("SELECT * FROM cloudflare_routes")}
        now = time.time()
        report = {"added": 0, "removed": 0, "errors": 0}

        # Routes no longer wanted: remove only what WebManager made. A row
        # whose tunnel rule WebManager added is forgotten only once the rule
        # is gone too, so a failed tunnel update is tried again next time.
        gone = [row for hostname, row in rows.items() if hostname not in wanted]
        ingress_remove, forget_after_ingress = set(), []
        for row in gone:
            try:
                if row["kind"] == "saas" and row["custom_hostname_id"]:
                    self.api.call("DELETE", f"/zones/{self.values['zone_id']}/custom_hostnames/"
                                            f"{row['custom_hostname_id']}")
                if row["kind"] == "tunnel_dns" and row["dns_record_id"] and row["zone_id"]:
                    self.api.call("DELETE", f"/zones/{row['zone_id']}/dns_records/{row['dns_record_id']}")
            except CloudflareError as exc:
                if "not found" not in str(exc).lower():
                    self._failed(row["id"], row["attempts"], exc)
                    report["errors"] += 1
                    continue
            database.execute("UPDATE cloudflare_routes SET custom_hostname_id = NULL, dns_record_id = NULL "
                             "WHERE id = ?", (row["id"],))
            if row["ingress_added"]:
                ingress_remove.add(row["hostname"].lower())
                forget_after_ingress.append(row["id"])
            else:
                database.execute("DELETE FROM cloudflare_routes WHERE id = ?", (row["id"],))
                report["removed"] += 1
        database.commit()

        # New or retrying routes.
        saas_in_use = database.execute(
            "SELECT COUNT(*) FROM cloudflare_routes WHERE kind = 'saas' AND status != 'waiting_cap'"
        ).fetchone()[0]
        ingress_add = set()
        for hostname, domain_id in sorted(wanted.items()):
            row = rows.get(hostname)
            if row is not None and row["status"] not in ("error", "waiting_cap"):
                if row["status"] != "live" and row["kind"] == "saas" and row["custom_hostname_id"]:
                    self._refresh_custom_hostname(row)
                continue
            if row is not None and row["next_attempt_at"] > now and row["status"] == "error":
                continue
            try:
                zone_id = self.zone_for(hostname)
                if zone_id:
                    record_id = self.ensure_cname(zone_id, hostname)
                    self._save(hostname, domain_id, "tunnel_dns", zone_id=zone_id, dns_record_id=record_id,
                               status="live", dns=[])
                else:
                    if (row is None or row["kind"] != "saas" or not row["custom_hostname_id"]) \
                            and saas_in_use >= self.values["max_custom_hostnames"]:
                        self._save(hostname, domain_id, "saas", zone_id=self.values["zone_id"], status="waiting_cap",
                                   error=f"WebManager's limit of {self.values['max_custom_hostnames']} custom "
                                         "hostnames is reached, so this address can't go live yet.", dns=[])
                        continue
                    if row is not None and row["custom_hostname_id"]:
                        result = _mapping(self.api.call(
                            "GET", f"/zones/{self.values['zone_id']}/custom_hostnames/{row['custom_hostname_id']}"))
                    else:
                        result = self.create_custom_hostname(hostname)
                        saas_in_use += 1
                    status, dns = self.custom_hostname_state(hostname, result)
                    self._save(hostname, domain_id, "saas", zone_id=self.values["zone_id"],
                               custom_hostname_id=result.get("id"), status=status, dns=dns)
                ingress_add.add(hostname)
                report["added"] += 1
            except CloudflareError as exc:
                existing = database.execute("SELECT id, attempts FROM cloudflare_routes WHERE hostname = ?",
                                            (hostname,)).fetchone()
                if existing is None:
                    self._save(hostname, domain_id, row["kind"] if row is not None else "saas",
                               status="error", error=str(exc), dns=[])
                    existing = database.execute("SELECT id, attempts FROM cloudflare_routes WHERE hostname = ?",
                                                (hostname,)).fetchone()
                self._failed(existing["id"], existing["attempts"], exc)
                report["errors"] += 1
            database.commit()

        # The tunnel: one read and one write for everything.
        try:
            added = self.apply_ingress(ingress_add, ingress_remove)
        except CloudflareError as exc:
            for hostname in ingress_add:
                row = database.execute("SELECT id, attempts FROM cloudflare_routes WHERE hostname = ?",
                                       (hostname,)).fetchone()
                if row is not None:
                    self._failed(row["id"], row["attempts"], CloudflareError(f"Tunnel: {exc}"))
            report["errors"] += 1
        else:
            for hostname in added:
                database.execute("UPDATE cloudflare_routes SET ingress_added = 1 WHERE hostname = ?", (hostname,))
            for route_id in forget_after_ingress:
                database.execute("DELETE FROM cloudflare_routes WHERE id = ?", (route_id,))
                report["removed"] += 1
        set_setting(database, LAST_SYNC_SETTING, _now_text())
        database.commit()
        return report

    def _refresh_custom_hostname(self, row):
        try:
            result = _mapping(self.api.call("GET", f"/zones/{self.values['zone_id']}/custom_hostnames/"
                                                   f"{row['custom_hostname_id']}"))
        except CloudflareError as exc:
            self.database.execute("UPDATE cloudflare_routes SET last_error = ?, updated_at = CURRENT_TIMESTAMP "
                                  "WHERE id = ?", (str(exc), row["id"]))
            return
        status, dns = self.custom_hostname_state(row["hostname"], result)
        self.database.execute(
            "UPDATE cloudflare_routes SET status = ?, dns_needed = ?, last_error = NULL, "
            "updated_at = CURRENT_TIMESTAMP WHERE id = ?", (status, json.dumps(dns), row["id"]))

    def _save(self, hostname, domain_id, kind, zone_id=None, custom_hostname_id=None, dns_record_id=None,
              status="waiting", error=None, dns=None):
        self.database.execute(
            """
            INSERT INTO cloudflare_routes (hostname, domain_id, kind, zone_id, custom_hostname_id, dns_record_id,
                                           status, last_error, dns_needed, attempts, next_attempt_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)
            ON CONFLICT(hostname) DO UPDATE SET
                domain_id = excluded.domain_id, kind = excluded.kind, zone_id = excluded.zone_id,
                custom_hostname_id = COALESCE(excluded.custom_hostname_id, cloudflare_routes.custom_hostname_id),
                dns_record_id = COALESCE(excluded.dns_record_id, cloudflare_routes.dns_record_id),
                status = excluded.status, last_error = excluded.last_error, dns_needed = excluded.dns_needed,
                attempts = CASE WHEN excluded.status = 'error' THEN cloudflare_routes.attempts ELSE 0 END,
                next_attempt_at = 0, updated_at = CURRENT_TIMESTAMP
            """,
            (hostname, domain_id, kind, zone_id, custom_hostname_id, dns_record_id, status,
             scrub(error, 500) if error else None, json.dumps(dns or [])),
        )

    def _failed(self, route_id, attempts, exc):
        delay = min(RETRY_FIRST_SECONDS * (2 ** int(attempts or 0)), RETRY_MAX_SECONDS)
        self.database.execute(
            "UPDATE cloudflare_routes SET status = 'error', last_error = ?, attempts = attempts + 1, "
            "next_attempt_at = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (scrub(str(exc), 500), time.time() + delay, route_id),
        )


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
        while not self._stop.is_set():
            self._wake.wait(SYNC_SECONDS)
            self._wake.clear()
            if self._stop.is_set():
                break
            time.sleep(2)  # let a burst of changes settle
            self.run_once()


def request_sync(app=None):
    """Ask the worker to sync soon (a site, alias or domain changed). Returns
    at once; does nothing when the worker isn't running."""
    app = app or current_app._get_current_object()
    worker = app.extensions.get("cloudflare_worker")
    if worker is not None:
        worker.request()
