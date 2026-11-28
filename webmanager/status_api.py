"""A read-only status feed for external monitors (GET /status/v1).

Off unless WEBMANAGER_STATUS_TOKEN is set (32+ characters): then it answers
only to ``Authorization: Bearer <token>``, optionally only from the exact
addresses in WEBMANAGER_STATUS_ALLOW. It never changes anything: no sign-in
session or peer token is accepted, nothing is written, and the answer is built
from what WebManager already knows (at most every 15 seconds). Health checks
and container details are refreshed in the background, never per request.

It never includes owner names or emails, app variables, repository addresses,
local paths, Nginx config, analytics, settings or tokens, and every error
text goes through scrub() first.
"""

import hashlib
import hmac
import re
import socket
import threading
import time
from datetime import datetime, timezone

from flask import Blueprint, abort, current_app, jsonify, request

from . import replication, system_metrics, update_status, version
from .db import get_db
from .domains import site_hostnames

bp = Blueprint("status_api", __name__)

MIN_TOKEN_LENGTH = 32
CACHE_SECONDS = 15
HEALTH_SECONDS = 300
INSPECT_SECONDS = 60
MAX_FAILED_ATTEMPTS = 10
FAILED_ATTEMPT_WINDOW_SECONDS = 60
MAX_TRACKED_FAILURES = 10_000

_URL_CREDENTIALS_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@")
_SECRET_VALUE_RE = re.compile(r"(?i)\b(token|key|password|secret)=[^\s&;,'\"]+")


def scrub(text, limit: int | None = None) -> str | None:
    """An error text safe to show a monitor: no user:pass@ in URLs, no values
    after token=, key=, password= or secret=, and cut to ``limit``."""
    if text is None:
        return None
    text = _URL_CREDENTIALS_RE.sub(r"\1", str(text))
    text = _SECRET_VALUE_RE.sub(lambda match: f"{match.group(1)}=***", text)
    if limit is not None and len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _iso(value) -> str | None:
    """A unix time or a stored UTC text ("YYYY-MM-DD HH:MM:SS") as ISO 8601 UTC."""
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)):
            moment = datetime.fromtimestamp(float(value), tz=timezone.utc)
        else:
            moment = datetime.fromisoformat(str(value).removesuffix(" UTC").replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
    except (ValueError, OSError, OverflowError):
        return None
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _short(commit) -> str | None:
    return str(commit)[:12] if commit else None


def _hash(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


class StatusFeed:
    def __init__(self, app):
        self.app = app
        token = (app.config.get("STATUS_TOKEN") or "").strip()
        self._token_hash = None
        if token and len(token) < MIN_TOKEN_LENGTH:
            app.logger.error(
                "WEBMANAGER_STATUS_TOKEN is shorter than %d characters, so the status feed (/status/v1) "
                "stays off. Make a long one with: openssl rand -hex 32", MIN_TOKEN_LENGTH,
            )
        elif token:
            self._token_hash = _hash(token)
        self.allow = {
            address.strip() for address in (app.config.get("STATUS_ALLOW") or "").split(",") if address.strip()
        }
        self._fails: dict[str, dict] = {}
        self._fails_lock = threading.Lock()
        self._cache: tuple[float, dict] | None = None
        self._cache_lock = threading.Lock()
        self._health: dict | None = None
        self._containers: dict[int, dict] = {}
        self._apps: tuple[bool, str] | None = None
        self._background: threading.Thread | None = None
        self._background_lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self._token_hash is not None

    # -- who may read it ---------------------------------------------------
    def check(self, authorization: str, ip: str) -> int | None:
        """None when the request may read the feed, else the HTTP status to
        refuse it with (403 outside the allowlist, 429 after too many failed
        attempts, 401 for a wrong or missing token)."""
        if self.allow and ip not in self.allow:
            current_app.logger.warning("Status feed: refused %s (not in WEBMANAGER_STATUS_ALLOW)", ip)
            return 403
        now = time.time()
        with self._fails_lock:
            if len(self._fails) > MAX_TRACKED_FAILURES:
                self._fails = {key: value for key, value in self._fails.items() if value["reset"] >= now}
            attempt = self._fails.get(ip)
            if attempt and attempt["reset"] > now and attempt["count"] >= MAX_FAILED_ATTEMPTS:
                current_app.logger.warning("Status feed: refused %s (too many failed attempts)", ip)
                return 429
        provided = authorization[7:] if authorization.startswith("Bearer ") else ""
        if provided and hmac.compare_digest(_hash(provided), self._token_hash):
            return None
        with self._fails_lock:
            attempt = self._fails.get(ip)
            if not attempt or attempt["reset"] < now:
                self._fails[ip] = {"count": 1, "reset": now + FAILED_ATTEMPT_WINDOW_SECONDS}
            else:
                attempt["count"] += 1
        current_app.logger.warning("Status feed: refused %s (%s token)", ip, "wrong" if provided else "missing")
        return 401

    # -- the answer ----------------------------------------------------------
    def body(self) -> dict:
        """The cached answer, rebuilt when older than 15 seconds."""
        self._start_background()
        with self._cache_lock:
            if self._cache and time.monotonic() - self._cache[0] < CACHE_SECONDS:
                return self._cache[1]
            built = self.build()
            self._cache = (time.monotonic(), built)
            return built

    def build(self) -> dict:
        database = get_db()
        return {
            "schema": 1,
            "generated_at": _iso(time.time()),
            "server": self._server(),
            "replication": self._replication(),
            "failover": self._failover(),
            "group": self._group(),
            "health": self._health,
            "hosting": self._hosting(),
            "sites": self._sites(database),
            "backups": self._backups(),
        }

    def _server(self) -> dict:
        app = self.app
        role = replication.server_role(app)
        status = update_status.read_update_status()
        metrics = system_metrics.collect_basic(app)
        memory = metrics.get("memory") or {}
        disk = metrics.get("disk") or {}
        watchdog = app.extensions.get("watchdog")
        from .mesh import _replica_number

        return {
            "hostname": socket.gethostname(),
            "role": role["role"],
            "promoted_at": _iso(role["promoted_at"]),
            "version": version.VERSION,
            "commit": _short(status.get("installed_commit") or update_status.installed_commit()),
            "update": {
                "state": status.get("state"),
                "message": scrub(status.get("message"), 300),
                "checked_at": _iso(status.get("checked_at")),
                "auto_install": bool(status.get("auto_install")),
            },
            "replica_number": _replica_number(app),
            "cpu_percent": metrics.get("cpu_percent"),
            "memory_percent": memory.get("percent"),
            "disk_percent": disk.get("percent"),
            "disk_free_mb": disk["free"] // (1024 * 1024) if disk.get("free") is not None else None,
            "watchdog_last_run_at": _iso(getattr(watchdog, "last_run", None)),
        }

    def _replication(self) -> dict | None:
        manager = self.app.extensions.get("replication_manager")
        if manager is None or not manager.is_replica:
            return None
        data = self.app.extensions.get("data_replication_manager")
        return {
            "database": {"last_sync_at": _iso(manager.last_sync_at), "last_error": scrub(manager.last_error, 300)},
            "data": {
                "last_sync_at": _iso(getattr(data, "last_sync_at", None)),
                "last_error": scrub(getattr(data, "last_error", None), 300),
            },
        }

    def _failover(self) -> dict | None:
        from . import failover

        situation = failover.state(self.app)
        if not situation:
            return None
        return {
            "kind": situation.get("kind"),
            "from": situation.get("from"),
            "primary": situation.get("primary"),
            "other_name": situation.get("other_name"),
            "error": scrub(situation.get("error"), 300),
        }

    def _group(self) -> list[dict]:
        hub = self.app.extensions.get("mesh_hub")
        if hub is None:
            return []
        return [
            {
                "hostname": entry.get("hostname"),
                "reachable": bool(entry.get("reachable")),
                "role": entry.get("role"),
                "version": entry.get("version"),
                "last_seen": entry.get("last_seen"),
                "update_state": entry.get("update_state"),
            }
            for entry in hub.entries()
        ]

    def _hosting(self) -> dict:
        from .watchdog import _port_open

        apps_enabled = bool(self.app.config.get("APPS_ENABLED"))
        ready, message = self._apps if self._apps is not None else (None, None)
        return {
            "site_web_server_up": _port_open(self.app.config["SITE_GATEWAY_PORT"]),
            "apps_enabled": apps_enabled,
            "apps_ready": ready if apps_enabled else False,
            "apps_message": scrub(message, 300) if apps_enabled else None,
        }

    def _sites(self, database) -> list[dict]:
        from .watchdog import uptime_summary

        watchdog = self.app.extensions.get("watchdog")
        states = watchdog.site_states() if watchdog is not None else {}
        runtime = self.app.extensions.get("runtime_manager")
        container_runtime = getattr(runtime, "container_runtime", None) if runtime else None
        readings = runtime.usage.latest() if container_runtime is not None and self.app.config.get(
            "APPS_ENABLED") else {}
        rows = database.execute(
            """
            SELECT sites.*, repositories.name AS repository_name, repositories.branch AS repository_branch,
                   repositories.current_commit AS repository_commit,
                   repositories.pending_commit AS repository_pending,
                   repositories.update_state AS repository_update_state,
                   repositories.update_error AS repository_update_error,
                   repositories.last_checked_at AS repository_checked_at,
                   repositories.last_refreshed_at AS repository_refreshed_at
            FROM sites LEFT JOIN repositories ON repositories.id = sites.repository_id
            ORDER BY sites.id
            """
        ).fetchall()
        sites = []
        for row in rows:
            state = states.get(row["id"])
            entry = {
                "id": row["id"],
                "name": row["name"],
                "kind": row["kind"],
                "status": row["status"],
                "hostnames": site_hostnames(database, row),
                "answering": (not state["down"]) if state is not None else None,
                "down_since": _iso(state.get("down_since")) if state is not None else None,
                "uptime_30d": uptime_summary(database, row["id"]),
                "last_error": scrub(row["last_error"], 300),
                "source": None,
                "app": None,
            }
            if row["repository_id"] is not None and row["repository_name"] is not None:
                entry["source"] = {
                    "repository": row["repository_name"],
                    "branch": row["repository_branch"],
                    "current_commit": _short(row["repository_commit"]),
                    "pending_commit": _short(row["repository_pending"]),
                    "update_state": row["repository_update_state"],
                    "update_error": scrub(row["repository_update_error"], 300),
                    "last_checked_at": _iso(row["repository_checked_at"]),
                    "last_update_at": _iso(row["repository_refreshed_at"]),
                }
            if row["kind"] == "app":
                container = self._containers.get(row["id"]) or {}
                name = container_runtime.container_name(row["id"]) if container_runtime is not None else None
                usage = readings.get(name) if name else None
                entry["app"] = {
                    "container_status": container.get("status"),
                    "restarts": container.get("restarts"),
                    "cpu_percent": (usage or {}).get("cpu_percent"),
                    "memory": _usage_memory(usage),
                    "app_memory_mb": row["app_memory_mb"],
                    "app_cpus": row["app_cpus"],
                }
            sites.append(entry)
        return sites

    def _backups(self) -> dict:
        from .backups import list_backups

        backups = list_backups(self.app)
        newest = backups[0] if backups else None
        scheduler = self.app.extensions.get("backup_scheduler")
        failure = getattr(scheduler, "last_failure", None)
        return {
            "newest_created_at": _iso(newest["created_at"]) if newest else None,
            "age_seconds": int(newest["age_seconds"]) if newest else None,
            "count": len(backups),
            "last_failure": {"message": scrub(failure["message"], 300), "at": _iso(failure["at"])}
            if failure else None,
        }

    # -- background: health checks and container details ---------------------
    def _start_background(self):
        if self.app.config.get("TESTING"):
            return  # tests call refresh_health() and refresh_containers() themselves
        with self._background_lock:
            if self._background is None or not self._background.is_alive():
                self._background = threading.Thread(target=self._refresh_loop, name="webmanager-status-feed",
                                                    daemon=True)
                self._background.start()

    def _refresh_loop(self):
        next_health = 0.0
        while True:
            now = time.monotonic()
            try:
                self.refresh_containers()
            except Exception:  # noqa: BLE001 - never stop the loop
                self.app.logger.exception("Status feed: couldn't read the containers")
            if now >= next_health:
                try:
                    self.refresh_health()
                except Exception:  # noqa: BLE001
                    self.app.logger.exception("Status feed: health checks failed")
                next_health = now + HEALTH_SECONDS
            time.sleep(INSPECT_SECONDS)

    def refresh_health(self):
        from . import health

        with self.app.test_request_context():
            report = health.run_checks(health.gather_inputs())
        self._health = {
            "checked_at": _iso(report.get("checked_at")),
            "counts": report.get("counts"),
            "checks": [
                {"id": item.get("id"), "title": item.get("title"), "status": item.get("status"),
                 "detail": scrub(item.get("detail"), 300)}
                for item in report.get("checks", [])
            ],
        }

    def refresh_containers(self):
        runtime = self.app.extensions.get("runtime_manager")
        if runtime is None or not self.app.config.get("APPS_ENABLED"):
            self._containers, self._apps = {}, None
            return
        self._apps = runtime.apps_status()
        container_runtime = runtime.container_runtime
        if container_runtime is None:
            self._containers = {}
            return
        with self.app.app_context():
            ids = [row["id"] for row in get_db().execute("SELECT id FROM sites WHERE kind = 'app'").fetchall()]
        found = {}
        for site_id in ids:
            info = container_runtime.inspect(container_runtime.container_name(site_id), timeout=10)
            found[site_id] = {
                "status": ((info or {}).get("State") or {}).get("Status"),
                "restarts": (info or {}).get("RestartCount"),
            }
        self._containers = found


def _usage_memory(usage) -> dict | None:
    if not usage:
        return None
    keys = ("memory_used", "memory_limit", "memory_percent")
    found = {key: usage.get(key) for key in keys if key in usage}
    return found or None


@bp.route("/status/v1", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
          provide_automatic_options=False)
def status():
    feed = current_app.extensions.get("status_feed")
    if feed is None or not feed.enabled:
        abort(404)  # exactly like an unknown address
    if request.method not in ("GET", "HEAD"):
        abort(405)
    refused = feed.check(request.headers.get("Authorization", ""), request.remote_addr or "")
    if refused:
        answer = jsonify({"error": {401: "A valid status token is needed.", 403: "Not allowed from this address.",
                                    429: "Too many failed attempts. Try again in a minute."}[refused]})
        answer.status_code = refused
        answer.headers["Cache-Control"] = "no-store"
        if refused == 401:
            answer.headers["WWW-Authenticate"] = 'Bearer realm="webmanager-status"'
        return answer
    answer = jsonify(feed.body())
    answer.headers["Cache-Control"] = "no-store"
    return answer
