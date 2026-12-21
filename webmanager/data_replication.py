"""Site/app data replication: Git checkouts and each app's own /data volume,
mirrored one-way from primary to replica.

Unlike webmanager/replication.py's database sync, this is a full re-sync
every interval - simple and safe, at the cost of being heavier for large
repositories or app data; there is no incremental diffing. A replica never
runs an app container against this data itself: only static sites are
started automatically once synced (safe - they're read-only, stateless
files). Apps stay stopped until this replica is promoted to primary, so
nothing ever writes to a copy of app data that the next sync round is
about to overwrite.
"""

import atexit
import contextlib
import http.client
import os
import posixpath
import re
import shutil
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request

from . import peer_http
from .apps import AppError

DATA_POLL_SECONDS = 60
TIMEOUT_SECONDS = 300
REPOSITORIES_PREFIX = "repositories"
APP_DATA_PREFIX = "app-data"

# Folders Git is still cloning into, or old copies being removed, next to a
# source's checkout (git_service.clone_repository): .<name>.clone-<hex> and
# .<name>.backup-<hex>. They come and go while the snapshot is being made.
TRANSIENT_RE = re.compile(r"^\..+\.(?:clone|backup)-[0-9a-f]{32}$")

bp = Blueprint("data_replication", __name__)


def _add_tree(archive, path: Path, arcname: str):
    """Add a folder like archive.add would, but leave out clones still being
    made and skip anything that disappears while it is read, instead of
    failing the whole snapshot (an update can swap a checkout meanwhile)."""
    try:
        info = archive.gettarinfo(str(path), arcname)
    except FileNotFoundError:
        return
    if info is None:  # a socket or other file tar can't hold
        return
    if info.isreg():
        try:
            with open(path, "rb") as handle:
                archive.addfile(info, handle)
        except FileNotFoundError:
            return
        return
    archive.addfile(info)
    if info.isdir():
        try:
            names = sorted(os.listdir(path))
        except (FileNotFoundError, NotADirectoryError):
            return
        for name in names:
            if not TRANSIENT_RE.match(name):
                _add_tree(archive, path / name, f"{arcname}/{name}")


def _link_stays_inside(relative: str, target: str) -> bool:
    """A symlink is only kept when it is relative and, resolved from the
    directory it lives in, stays inside the extracted tree."""
    if not target or target.startswith("/"):
        return False
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(relative), target))
    return resolved != ".." and not resolved.startswith("../") and not posixpath.isabs(resolved)


def _safe_members(members, strip_prefix: str):
    """Members under strip_prefix/, with that prefix removed and checked so
    extraction can never write outside the target directory: no absolute or
    ".." names, only files/directories/contained symlinks (no hard links or
    device nodes), and no setuid/setgid/sticky bits. The archive comes from
    an authenticated peer, but a compromised or impersonated primary must
    not be able to plant files elsewhere on this server."""
    safe = []
    for member in members:
        name = member.name
        if name == strip_prefix:
            continue
        if not name.startswith(strip_prefix + "/"):
            continue
        relative = name[len(strip_prefix) + 1 :]
        if not relative or relative.startswith("/") or ".." in Path(relative).parts:
            continue
        if member.issym():
            if not _link_stays_inside(relative, member.linkname):
                continue
        elif not (member.isfile() or member.isdir()):
            continue
        member.name = relative
        member.mode &= 0o755
        member.uid = member.gid = 0
        member.uname = member.gname = ""
        safe.append(member)
    return safe


class DataReplicationManager:
    """On a replica, periodically mirrors the primary's site/app data."""

    def __init__(self, app, primary_url: str, token: str):
        self.app = app
        self.primary_url = primary_url.rstrip("/") if primary_url else ""
        self.token = token
        self._stop_event = threading.Event()
        self._thread = None
        self.last_sync_at = None
        self.last_error = None
        # Held while a pulled snapshot is being applied, and by promote(): once
        # this server is a primary, a sync that was still running must not
        # replace its files or its apps' data.
        self._apply_lock = threading.Lock()

    @property
    def is_replica(self) -> bool:
        return bool(self.primary_url)

    def start(self):
        if not self.is_replica or (self._thread and self._thread.is_alive()):
            return
        self._thread = threading.Thread(target=self._run, name="webmanager-data-replication", daemon=True)
        self._thread.start()
        atexit.register(self.stop)

    def stop(self):
        self._stop_event.set()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=10)

    def promote(self):
        """Stop mirroring data, in memory, right away. See
        ReplicationManager.promote() for what makes it survive a restart."""
        self.stop()
        with self._apply_lock:
            self.primary_url = ""
        self._stop_event = threading.Event()

    def _run(self):
        # This thread's own stop signal (see ReplicationManager._run).
        stop = self._stop_event
        if stop.is_set():
            return
        self.stop_leftover_apps()
        self._sync_safely()
        while not stop.wait(DATA_POLL_SECONDS):
            self._sync_safely()

    def _sync_safely(self):
        # An unexpected error must not end the thread: the replica would then
        # silently stop mirroring app data until WebManager restarts.
        try:
            self.sync_once()
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            self.app.logger.exception("Data replication: sync failed unexpectedly; retrying next round")

    def stop_leftover_apps(self):
        """A replica never runs apps. If this server was a primary before
        (it rejoined another server as a replica), its app containers may
        still be running; stop them before the first sync overwrites their
        data."""
        try:
            stopped = self.app.extensions["runtime_manager"].stop_running_apps()
        except (AppError, OSError) as exc:
            self.app.logger.warning("Data replication: could not stop this server's apps: %s", exc)
            return
        if stopped:
            self.app.logger.warning(
                "This server is a replica, so its running apps were stopped: %s", ", ".join(stopped)
            )

    def sync_once(self) -> bool:
        """Pull and apply one data snapshot from the primary. Public so an
        admin action ("sync now") can trigger it on demand too."""
        if not self.is_replica:
            return False
        try:
            self._pull_and_apply()
        except (AppError, OSError, RuntimeError, tarfile.TarError) as exc:
            self.last_error = str(exc)
            self.app.logger.warning("Data replication: could not sync from primary: %s", exc)
            return False
        if not self.is_replica:
            return False
        self.last_error = None
        self.last_sync_at = time.time()
        # Safe immediately: static sites are read-only, stateless files.
        # Apps stay stopped until this replica is promoted. Hold the database
        # replication lock: that thread swaps the database file (os.replace)
        # every few seconds, and writing through a connection to the replaced
        # file fails with "attempt to write a readonly database".
        replication = self.app.extensions.get("replication_manager")
        lock = getattr(replication, "_sync_lock", None) or contextlib.nullcontext()
        with lock:
            self.app.extensions["runtime_manager"].restore_sites(include_apps=False)
        return True

    def _pull_and_apply(self):
        primary_url = self.primary_url
        if not primary_url:
            raise RuntimeError("This server is not a replica (any more).")
        req = urllib.request.Request(
            f"{primary_url}/replication/data-snapshot",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        descriptor, temporary_name = tempfile.mkstemp(prefix=".data-sync-", suffix=".tar")
        os.close(descriptor)
        temporary_path = Path(temporary_name)
        try:
            try:
                with peer_http.open_peer(req, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310 - configured primary URL
                    if response.status != 200:
                        raise RuntimeError(f"Primary returned HTTP {response.status}.")
                    with open(temporary_path, "wb") as handle:
                        shutil.copyfileobj(response, handle)
            except (urllib.error.URLError, http.client.HTTPException) as exc:
                raise RuntimeError(
                    f"Could not reach primary {primary_url}: "
                    f"{peer_http.describe_failure(exc, TIMEOUT_SECONDS)}"
                ) from exc
            with self._apply_lock:
                if not self.is_replica:
                    raise RuntimeError(
                        "This server was promoted while a copy was on its way; the copy was dropped."
                    )
                self._apply_snapshot(temporary_path)
        finally:
            temporary_path.unlink(missing_ok=True)

    def _apply_snapshot(self, archive_path: Path):
        repository_root = Path(self.app.config["REPOSITORY_ROOT"])
        runtime = self.app.extensions["runtime_manager"].container_runtime
        with tarfile.open(archive_path, mode="r") as archive:
            members = archive.getmembers()
            repo_members = _safe_members(
                [m for m in members if m.name == REPOSITORIES_PREFIX or m.name.startswith(REPOSITORIES_PREFIX + "/")],
                REPOSITORIES_PREFIX,
            )
            app_members = [
                member
                for member in members
                if member.name.startswith(APP_DATA_PREFIX + "/") and member.name.endswith(".tar")
            ]

            # Build the new tree next to the live one and swap it in, so a
            # failed extraction never leaves the sites with no files.
            staging = repository_root.with_name(repository_root.name + ".incoming")
            previous = repository_root.with_name(repository_root.name + ".previous")
            shutil.rmtree(staging, ignore_errors=True)
            shutil.rmtree(previous, ignore_errors=True)
            staging.mkdir(parents=True)
            try:
                if repo_members:
                    extra = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
                    archive.extractall(path=staging, members=repo_members, **extra)
                if repository_root.exists():
                    os.replace(repository_root, previous)
                os.replace(staging, repository_root)
            except BaseException:
                shutil.rmtree(staging, ignore_errors=True)
                if not repository_root.exists() and previous.exists():
                    os.replace(previous, repository_root)
                raise
            shutil.rmtree(previous, ignore_errors=True)

            if app_members and runtime is not None:
                # Docker bind-mounts this folder into a throwaway container,
                # so it must be somewhere the Docker daemon can see. The
                # system /tmp is not: webmanager.service runs with
                # PrivateTmp=true, so a /tmp folder exists only inside this
                # service and the mount comes up empty ("tar: can't open
                # '/backup/N.tar'"). The data folder is a real path.
                with tempfile.TemporaryDirectory(
                    prefix=".app-restore-", dir=self.app.instance_path
                ) as scratch:
                    scratch_path = Path(scratch)
                    for member in app_members:
                        site_id = member.name[len(APP_DATA_PREFIX) + 1 : -len(".tar")]
                        if not site_id.isdigit():
                            continue
                        extracted = archive.extractfile(member)
                        if extracted is None:
                            continue
                        tar_path = scratch_path / f"{site_id}.tar"
                        with open(tar_path, "wb") as handle:
                            shutil.copyfileobj(extracted, handle)
                        try:
                            runtime.restore_data(runtime.volume_name(int(site_id)), tar_path)
                        except AppError as exc:
                            self.app.logger.warning(
                                "Data replication: could not restore app %s's data: %s",
                                site_id,
                                exc,
                            )


@bp.get("/replication/data-snapshot")
def data_snapshot():
    hub = current_app.extensions.get("mesh_hub")
    if hub is None or not hub.authorize_sensitive(
        request.headers.get("Authorization", ""), request.remote_addr or ""
    ):
        return jsonify({"error": "Invalid or missing peer token"}), 401

    from .db import get_db

    repository_root = Path(current_app.config["REPOSITORY_ROOT"])
    runtime = current_app.extensions["runtime_manager"].container_runtime
    descriptor, archive_name = tempfile.mkstemp(prefix="wm-data-snapshot-", suffix=".tar")
    os.close(descriptor)
    archive_path = Path(archive_name)
    scratch_dir = tempfile.mkdtemp(prefix="wm-app-backup-")
    try:
        with tarfile.open(archive_path, mode="w") as archive:
            if repository_root.is_dir():
                _add_tree(archive, repository_root, REPOSITORIES_PREFIX)
            if runtime is not None:
                app_ids = [
                    row["id"]
                    for row in get_db().execute("SELECT id FROM sites WHERE kind = 'app'").fetchall()
                ]
                for site_id in app_ids:
                    name = runtime.container_name(site_id)
                    exported = runtime.backup_data(name, Path(scratch_dir) / str(site_id))
                    if exported is not None:
                        archive.add(exported, arcname=f"{APP_DATA_PREFIX}/{site_id}.tar")
    except Exception:
        archive_path.unlink(missing_ok=True)
        shutil.rmtree(scratch_dir, ignore_errors=True)
        raise
    shutil.rmtree(scratch_dir, ignore_errors=True)

    def stream():
        try:
            with open(archive_path, "rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    yield chunk
        finally:
            archive_path.unlink(missing_ok=True)

    response = current_app.response_class(stream(), mimetype="application/x-tar")
    response.headers["Cache-Control"] = "no-store"
    return response
