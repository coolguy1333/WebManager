"""Keeping a replica's own configuration the same as its primary's.

The database (users, plans, limits, domains including people's own domains,
sites and apps with their encrypted settings and secrets, notifications,
server names) is mirrored by replication.py, and Git checkouts and app data
by data_replication.py. The session/encryption key is fetched at start and
kept in ``secret.key``. What is left lives outside the database, and a
promoted replica needs it to take over with no manual steps:

- the dashboard settings in /etc/webmanager/webmanager.env that are the same
  for the whole group (``SYNCED_KEYS``), and the Google sign-in client;
- the SSH deploy key Git uses for private repositories, and its known_hosts.

What stays per server (``PER_SERVER``): its own address, role and peer
token, the machine's paths and ports, and whether the dashboard there is
reached over https or through a local proxy. App memory and CPU values are
clamped to what the replica's machine has.

Everything is sent only over the authenticated peer channel
(``/replication/config-sync`` needs the peer token), checked again on the
replica, and written the way the primary has it: settings through the same
root helper and settings_editor checks as the Settings tab (so
WEBMANAGER_DASHBOARD_SETTINGS=0 is respected), the key with 0700/0600/0644.
"""

import hashlib
import http.client
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request

from . import peer_http, settings_editor

CHECK_SECONDS = 60
TIMEOUT_SECONDS = 20
# A settings change that failed on the replica isn't asked for again (each
# try restarts WebManager) until this long has passed or the primary changes.
RETRY_FAILED_SECONDS = 3600
STATUS_FILE = "sync-status.json"

PER_SERVER_KEYS = {"WEBMANAGER_SESSION_COOKIE_SECURE", "WEBMANAGER_TRUST_PROXY"}
SYNCED_KEYS = [
    setting["key"] for setting in settings_editor.SETTINGS + settings_editor.SYNC_ONLY_SETTINGS
    if setting["key"] not in PER_SERVER_KEYS
]
MEMORY_KEYS = {"WEBMANAGER_APP_MAX_MEMORY_MB", "WEBMANAGER_APP_DEFAULT_MEMORY_MB"}
CPU_KEYS = {"WEBMANAGER_APP_MAX_CPUS", "WEBMANAGER_APP_CPUS"}
PER_SERVER = (
    "This server's own address (WEBMANAGER_HOST, WEBMANAGER_PORT, WEBMANAGER_GOOGLE_REDIRECT_URI)",
    "Its role and primary (WEBMANAGER_REPLICA_OF), peer token and list of servers",
    "Paths, ports and programs (data folder, site ports, Nginx, container runtime)",
    "Whether app hosting is on (Docker is set up per machine)",
    "Secure cookies and proxy trust (depend on how this server is reached)",
    "App memory and CPU limits above what this machine has (clamped to it)",
)

KEY_NAMES = ("id_ed25519", "id_ecdsa", "id_rsa")
PUBLIC_KEY_RE = re.compile(r"^(ssh-ed25519|ecdsa-sha2-nistp(256|384|521)|ssh-rsa) [A-Za-z0-9+/]+={0,3}( [ -~]{0,200})?$")
PRIVATE_KEY_RE = re.compile(
    r"^-----BEGIN (OPENSSH|EC|RSA) PRIVATE KEY-----\n[A-Za-z0-9+/=\n:,-]+\n-----END (OPENSSH|EC|RSA) PRIVATE KEY-----\n?$"
)
MAX_PRIVATE_KEY = 16 * 1024
MAX_KNOWN_HOSTS = 256 * 1024

bp = Blueprint("config_sync", __name__)
_status_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Sync status (shown under System → Servers → Sync status)
# ---------------------------------------------------------------------------
def _status_path(app) -> Path:
    return Path(app.config.get("MESH_STATE_DIR") or app.instance_path) / STATUS_FILE


def load_status(app) -> dict:
    try:
        data = json.loads(_status_path(app).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record(app, item: str, state: str, detail: str = "", **extra):
    """state: "ok", "pending", "skipped" or "error"."""
    with _status_lock:
        data = load_status(app)
        entry = {"state": state, "detail": detail[:500], "at": int(time.time())}
        if state == "ok":
            entry["ok_at"] = entry["at"]
        elif isinstance(data.get(item), dict) and data[item].get("ok_at"):
            entry["ok_at"] = data[item]["ok_at"]
        entry.update(extra)
        data[item] = entry
        path = _status_path(app)
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".sync-status.", dir=path.parent)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.chmod(temporary, 0o640)
        os.replace(temporary, path)


# ---------------------------------------------------------------------------
# Primary: what replicas copy
# ---------------------------------------------------------------------------
def _home(app) -> Path:
    """Where Git's ssh looks for keys: the service's HOME (the data folder)."""
    return Path(app.config.get("SSH_HOME") or os.environ.get("HOME") or app.instance_path)


def deploy_key_payload(app) -> dict | None:
    ssh = _home(app) / ".ssh"
    for name in KEY_NAMES:
        private, public = ssh / name, ssh / f"{name}.pub"
        if private.is_file() and public.is_file():
            known = ssh / "known_hosts"
            return {
                "name": name,
                "private": private.read_text(encoding="utf-8"),
                "private_mode": private.stat().st_mode & 0o777,
                "public": public.read_text(encoding="utf-8").strip(),
                "public_mode": public.stat().st_mode & 0o777,
                "known_hosts": known.read_text(encoding="utf-8") if known.is_file() else "",
                "known_hosts_mode": (known.stat().st_mode & 0o777) if known.is_file() else 0o644,
            }
    return None


def primary_payload(app) -> dict:
    values = settings_editor.current_values(app.config, include_sync_only=True)
    return {
        "format": 1,
        "settings": {key: values.get(key, "") for key in SYNCED_KEYS},
        "deploy_key": deploy_key_payload(app),
    }


@bp.get("/replication/config-sync")
def config_sync_endpoint():
    hub = current_app.extensions.get("mesh_hub")
    if hub is None or not hub.authorize_sensitive(
        request.headers.get("Authorization", ""), request.remote_addr or ""
    ):
        return jsonify({"error": "Invalid or missing peer token"}), 401
    manager = current_app.extensions.get("replication_manager")
    if manager is not None and manager.is_replica:
        return jsonify({"error": "This server is a replica; ask its primary."}), 409
    try:
        payload = primary_payload(current_app)
    except OSError as exc:
        return jsonify({"error": f"Could not read the deploy key: {exc}"}), 500
    response = jsonify(payload)
    response.headers["Cache-Control"] = "no-store"
    return response


# ---------------------------------------------------------------------------
# Replica: checking and applying
# ---------------------------------------------------------------------------
def _host_capacity():
    from .app_limits import host_capacity

    return host_capacity()


def desired_settings(remote: dict) -> tuple[dict, list[str]]:
    """The primary's values, checked again here and clamped to this machine.
    Returns ({key: value}, [problems])."""
    values, problems = {}, []
    if not isinstance(remote, dict):
        return values, ["The primary sent no settings."]
    host = _host_capacity()
    for key in SYNCED_KEYS:
        if key not in remote:
            continue  # an older primary: leave this one as it is
        try:
            value = settings_editor.normalize(key, remote[key], allow_sync_only=True)
            if not settings_editor.SAFE_VALUE_RE.fullmatch(value):
                raise ValueError(f"{settings_editor.BY_KEY[key]['label']}: refused.")
        except (ValueError, TypeError) as exc:
            problems.append(str(exc))
            continue
        if key in MEMORY_KEYS and host["memory_mb"] and int(value) > host["memory_mb"]:
            value = str(host["memory_mb"])
        if key in CPU_KEYS and float(value) > host["cpus"]:
            value = f"{float(host['cpus']):g}"
        values[key] = value
    return values, problems


def apply_settings(app, remote: dict):
    from . import server_control

    desired, problems = desired_settings(remote)
    current = settings_editor.current_values(app.config, include_sync_only=True)
    changes = {key: value for key, value in desired.items() if current.get(key) != value}
    labels = ", ".join(settings_editor.BY_KEY[key]["label"] for key in changes)
    if problems:
        record(app, "settings", "error", "Not applied (refused here): " + "; ".join(problems))
        return
    if not changes:
        record(app, "settings", "ok", f"Same as the primary ({len(desired)} settings).")
        return
    if not server_control.settings_allowed():
        record(app, "settings", "skipped",
               f"Different from the primary ({labels}), but changing settings from WebManager is off on this "
               "server (WEBMANAGER_DASHBOARD_SETTINGS=0). Edit /etc/webmanager/webmanager.env here.")
        return
    status = server_control.read_status()
    if status and status["state"] in server_control.BUSY_STATES:
        record(app, "settings", "pending", f"Waiting for another change here to finish ({labels}).")
        return
    fingerprint = hashlib.sha256(json.dumps(changes, sort_keys=True).encode()).hexdigest()
    previous = load_status(app).get("settings") or {}
    if (
        previous.get("fingerprint") == fingerprint
        and time.time() - (previous.get("requested_at") or 0) < RETRY_FAILED_SECONDS
    ):
        if status and status.get("action") == "settings" and status["state"] == "error":
            record(app, "settings", "error",
                   f"Saving {labels} failed here: {status['message']} Tried again in an hour.",
                   fingerprint=fingerprint, requested_at=previous.get("requested_at"))
        return  # requested already; WebManager restarts when it's saved
    try:
        server_control.request_settings({"source": settings_editor.SYNC_SOURCE, "changes": changes})
    except OSError as exc:
        record(app, "settings", "error", f"Could not file the change: {exc}")
        return
    record(app, "settings", "pending", f"Saving {labels} like the primary; WebManager restarts.",
           fingerprint=fingerprint, requested_at=int(time.time()))


def _write_private(path: Path, text: str, mode: int):
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def check_deploy_key(key) -> str | None:
    """Why a deploy key from the primary is refused, or None."""
    if not isinstance(key, dict):
        return "malformed"
    if key.get("name") not in KEY_NAMES:
        return "unknown key name"
    private, public, known = key.get("private"), key.get("public"), key.get("known_hosts", "")
    if not isinstance(private, str) or len(private) > MAX_PRIVATE_KEY or not PRIVATE_KEY_RE.fullmatch(private):
        return "the private key isn't an SSH private key"
    if not isinstance(public, str) or len(public) > 2000 or not PUBLIC_KEY_RE.fullmatch(public):
        return "the public key isn't an SSH public key"
    if not isinstance(known, str) or len(known) > MAX_KNOWN_HOSTS or any(
        ch in known for ch in ("\0", "\r")
    ):
        return "known_hosts isn't plain text"
    return None


def apply_deploy_key(app, key):
    if key is None:
        record(app, "deploy_key", "ok", "The primary has no deploy key; nothing to copy.")
        return
    problem = check_deploy_key(key)
    if problem:
        record(app, "deploy_key", "error", f"Refused the primary's deploy key: {problem}.")
        return
    ssh = _home(app) / ".ssh"
    try:
        ssh.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(ssh, 0o700)
        # The same permissions as on the primary, but never looser than
        # ssh needs: private key owner-only, the rest not writable by others.
        files = (
            (ssh / key["name"], key["private"], int(key.get("private_mode") or 0o600) & 0o600 or 0o600),
            (ssh / f"{key['name']}.pub", key["public"] + "\n", int(key.get("public_mode") or 0o644) & 0o644 or 0o644),
        )
        if key.get("known_hosts"):
            files += ((ssh / "known_hosts", key["known_hosts"], int(key.get("known_hosts_mode") or 0o644) & 0o644 or 0o644),)
        changed = False
        for path, text, mode in files:
            try:
                same = path.read_text(encoding="utf-8") == text and (path.stat().st_mode & 0o777) == mode
            except OSError:
                same = False
            if not same:
                _write_private(path, text, mode)
                changed = True
    except OSError as exc:
        record(app, "deploy_key", "error", f"Could not write the deploy key: {exc}")
        return
    record(app, "deploy_key", "ok", ("Copied the primary's deploy key." if changed
                                     else "Same deploy key as the primary."))


def apply_payload(app, payload) -> None:
    if not isinstance(payload, dict) or payload.get("format") != 1:
        record(app, "settings", "error", "The primary sent something this version doesn't understand.")
        return
    apply_deploy_key(app, payload.get("deploy_key"))
    apply_settings(app, payload.get("settings"))


class ConfigSyncManager:
    """On a replica, copies the primary's settings and deploy key every
    CHECK_SECONDS. Inert on a primary."""

    def __init__(self, app, primary_url: str, token: str):
        self.app = app
        self.primary_url = primary_url.rstrip("/") if primary_url else ""
        self.token = token
        self._stop_event = threading.Event()
        self._thread = None
        self.last_sync_at = None
        self.last_error = None

    @property
    def is_replica(self) -> bool:
        return bool(self.primary_url)

    def start(self):
        if not self.is_replica or (self._thread and self._thread.is_alive()):
            return
        self._thread = threading.Thread(target=self._run, name="webmanager-config-sync", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()

    def promote(self):
        self.stop()
        self.primary_url = ""
        self._stop_event = threading.Event()

    def _run(self):
        # This thread's own stop signal: promote() puts a fresh one on the manager.
        stop = self._stop_event
        # Let the database mirror go first.
        if stop.wait(10):
            return
        while True:
            try:
                self.sync_once()
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                self.last_error = str(exc)
                self.app.logger.exception("Config sync failed unexpectedly; retrying next round")
            if stop.wait(CHECK_SECONDS):
                return

    def fetch(self) -> dict:
        req = urllib.request.Request(
            f"{self.primary_url}/replication/config-sync",
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"},
        )
        try:
            with peer_http.open_peer(req, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310 - configured primary
                body = response.read(1024 * 1024 + 1)
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            raise RuntimeError(f"Could not reach the primary: {peer_http.describe_failure(exc, TIMEOUT_SECONDS)}") from exc
        if len(body) > 1024 * 1024:
            raise RuntimeError("The primary's answer was too large.")
        try:
            return json.loads(body)
        except ValueError as exc:
            raise RuntimeError("The primary's answer wasn't JSON.") from exc

    def sync_once(self) -> bool:
        if not self.is_replica:
            return False
        with self.app.app_context():
            try:
                payload = self.fetch()
            except RuntimeError as exc:
                self.last_error = str(exc)
                record(self.app, "connection", "error", str(exc))
                return False
            if not self.is_replica:  # promoted while the answer was on its way
                return False
            record(self.app, "connection", "ok", "Reached the primary.")
            apply_payload(self.app, payload)
        self.last_error = None
        self.last_sync_at = time.time()
        return True


def status_rows(app) -> list[dict]:
    """What a replica copies and how it went, for the Sync status card."""
    stored = load_status(app)
    db_manager = app.extensions.get("replication_manager")
    data_manager = app.extensions.get("data_replication_manager")

    def live(manager, what):
        if manager is None:
            return {"state": "unknown", "detail": "", "at": None}
        if manager.last_error:
            return {"state": "error", "detail": manager.last_error, "at": manager.last_sync_at}
        if manager.last_sync_at:
            return {"state": "ok", "detail": what, "at": manager.last_sync_at}
        return {"state": "pending", "detail": "Not synced yet since WebManager started.", "at": None}

    def stored_row(item, empty):
        entry = stored.get(item)
        if not isinstance(entry, dict):
            return {"state": "pending", "detail": empty, "at": None}
        return {"state": entry.get("state", "unknown"), "detail": entry.get("detail", ""),
                "at": entry.get("ok_at")}  # the last time it was in sync, not the last try

    from datetime import datetime, timezone

    def when(value):
        return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if value else None

    rows = [
        {"name": "Database", "what": "People, teams, plans and limits, domains (including people's own), "
         "sites and apps with their settings and secrets, notifications, server names",
         **live(db_manager, "Every 15 seconds.")},
        {"name": "Site and app data", "what": "Git checkouts and each app's /data folder",
         **live(data_manager, "Every 60 seconds.")},
        {"name": "Settings", "what": "The dashboard settings and the Google sign-in client",
         **stored_row("settings", "Not checked yet.")},
        {"name": "Deploy key", "what": "The SSH key for private Git repositories, and known_hosts",
         **stored_row("deploy_key", "Not checked yet.")},
        {"name": "Encryption key", "what": "Signs sign-ins and encrypts app secrets; fetched when WebManager starts",
         "state": "ok" if app.config.get("SECRET_KEY") else "error", "detail": "", "at": None},
    ]
    for row in rows:
        row["at"] = when(row["at"])
    return rows
