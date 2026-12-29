import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path


from . import app_limits, apps as app_support
from .db import get_db
from .domains import site_hostname, site_hostnames
from .managed_files import ensure_directory, remove_stale_temporary_files, write_managed_file
from .usage_sampler import UsageSampler
from .nginx import (
    NginxConfigError,
    build_app_config,
    build_main_config,
    build_paused_site_config,
    drop_ipv6_listeners,
    ipv6_loopback_available,
    route_site_config,
    upgrade_legacy_site_config,
    validate_site_config,
)


class RuntimeErrorDetail(RuntimeError):
    pass


# Calls to the container daemon made while a page is loading give up sooner
# than the ones that build or start apps, so a stuck daemon slows a page down
# for seconds rather than half a minute.
PAGE_CALL_TIMEOUT = 8


def _tidy_nginx_output(text: str) -> str:
    """Nginx repeats the same failure several times while it retries (bind()
    errors, for example); show each distinct line once."""
    seen = []
    for line in (text or "").splitlines():
        line = line.strip()
        if line and line not in seen:
            seen.append(line)
    return "\n".join(seen)


def port_is_available(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind(("0.0.0.0", port))
        except OSError:
            return False
    return True


def allocate_port(database, minimum: int, maximum: int, requested: int | None = None) -> int:
    used = {row["port"] for row in database.execute("SELECT port FROM sites").fetchall()}
    if requested is not None:
        if requested < minimum or requested > maximum:
            raise RuntimeErrorDetail(f"Port must be between {minimum} and {maximum}.")
        if requested in used or not port_is_available(requested):
            raise RuntimeErrorDetail(f"Port {requested} is already in use.")
        return requested

    for port in range(minimum, maximum + 1):
        if port not in used and port_is_available(port):
            return port
    raise RuntimeErrorDetail("No available site ports remain in the configured range.")


def _container_env_value(info, key):
    """One variable from a container's inspect data, or None."""
    for item in ((info or {}).get("Config") or {}).get("Env") or []:
        name, _sep, value = str(item).partition("=")
        if name == key:
            return value
    return None


class RuntimeManager:
    # How long "the container runtime is reachable" (or not) is remembered, so
    # page loads don't each ask the runtime. A failure is rechecked sooner.
    RUNTIME_OK_SECONDS = 30
    RUNTIME_DOWN_SECONDS = 5

    def __init__(self, app):
        self.app = app
        self.processes: dict[int, subprocess.Popen] = {}
        self._app_locks: dict[int, threading.Lock] = {}
        self._app_locks_guard = threading.Lock()
        # One change to the managed Nginx at a time. Apps start in parallel
        # threads (several at once after a restart or an update); without
        # this, one start deleted another's config file while Nginx was
        # testing it, and two starts each launched an Nginx (the second
        # failing with "Address already in use").
        self._nginx_lock = threading.RLock()
        # Sites between "config written" and "marked running": every config
        # write keeps their files, so another start can't remove them.
        self._activating: set[int] = set()
        self._runtime_check: tuple[str, float, tuple[bool, str]] | None = None
        # Pages never call `docker stats` themselves (it takes a second or
        # more); they read the newest sample this keeps while somebody watches.
        self.usage = UsageSampler(
            self._sample_usage,
            background=app is not None and not app.config.get("TESTING"),
            logger=app.logger if app is not None else None,
        )

    # ------------------------------------------------------------------
    # App hosting (containers)
    # ------------------------------------------------------------------
    @property
    def container_runtime(self):
        if not self.app.config.get("APPS_ENABLED"):
            return None
        binary = app_support.ContainerRuntime.detect(self.app.config.get("CONTAINER_RUNTIME", ""))
        if not binary:
            return None
        return app_support.ContainerRuntime(
            binary,
            Path(self.app.instance_path) / "app-work",
            self.app.logger,
            build_limits=app_support.default_build_limits(
                self.app.config.get("APP_BUILD_MEMORY_MB"), self.app.config.get("APP_BUILD_CPUS")
            ),
        )

    def stop_running_apps(self) -> list[str]:
        """Stop every running app container on this server and return their
        names. Used when this server starts as a replica: a former primary
        that rejoins as a replica would otherwise keep its apps running
        against data that each sync round overwrites."""
        runtime = self.container_runtime
        if runtime is None:
            return []
        names = runtime.running_app_names()
        for name in names:
            runtime.stop(name)
        return names

    def apps_status(self):
        """(enabled, message) describing whether apps can run here."""
        if not self.app.config.get("APPS_ENABLED"):
            return False, "App hosting is turned off. A super admin can turn it on under System → App hosting."
        runtime = self.container_runtime
        if runtime is None:
            return False, "No container runtime found. Install Docker or Podman."
        if not self.nginx_binary:
            return False, "App hosting needs Nginx."
        ok, detail = self._runtime_reachable(runtime)
        if not ok:
            return False, f"The container runtime isn't reachable: {detail}"
        return True, f"{Path(runtime.binary).name} {detail}"

    def _runtime_reachable(self, runtime) -> tuple[bool, str]:
        """runtime.available(), remembered briefly: it is a call to the
        container daemon, and several pages make it on every view."""
        now = time.monotonic()
        cached = self._runtime_check
        if cached and cached[0] == runtime.binary and now < cached[1]:
            return cached[2]
        result = runtime.available()
        lifetime = self.RUNTIME_OK_SECONDS if result[0] else self.RUNTIME_DOWN_SECONDS
        self._runtime_check = (runtime.binary, now + lifetime, result)
        return result

    def _sample_usage(self) -> dict[str, dict]:
        """One reading of every running app container (slow: runs `docker stats`)."""
        runtime = self.container_runtime
        if runtime is None:
            return {}
        # `docker stats NAME...` fails for all of them if one stopped since
        # `docker ps`, so look again once before giving up.
        for _attempt in range(2):
            names = runtime.running_app_names()
            if not names:
                return {}
            readings = runtime.stats_many(names)
            if readings:
                return readings
        return {}

    def _app_lock(self, site_id):
        with self._app_locks_guard:
            return self._app_locks.setdefault(site_id, threading.Lock())

    @contextmanager
    def _activating_site(self, site_id: int):
        with self._nginx_lock:
            self._activating.add(site_id)
        try:
            yield
        finally:
            with self._nginx_lock:
                self._activating.discard(site_id)

    def start_app_async(self, site_id: int, force: bool = False) -> bool:
        """Start/rebuild an app in the background. Returns False if busy."""
        lock = self._app_lock(site_id)
        if not lock.acquire(blocking=False):
            return False
        try:
            with self.app.app_context():
                database = get_db()
                row = database.execute("SELECT status FROM sites WHERE id = ?", (site_id,)).fetchone()
                # Its last start failed: build the image again instead of reusing
                # it, so a fix (in WebManager or the base image) takes effect
                # without waiting for a new commit. Docker's cache keeps it quick.
                rebuild = bool(row and row["status"] == "error")
                database.execute(
                    "UPDATE sites SET status = 'starting', last_error = NULL, "
                    "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (site_id,),
                )
                database.commit()
        except BaseException:
            # Nothing was started (the database was busy): without this the
            # app would answer "busy" to every start until WebManager restarts.
            lock.release()
            raise

        def worker():
            try:
                with self.app.app_context():
                    try:
                        self._start_app(site_id, force=force, rebuild=rebuild)
                    except RuntimeErrorDetail as exc:
                        self.app.logger.warning("App %s failed to start: %s", site_id, exc)
                    except Exception as exc:  # noqa: BLE001 - never leave the app stuck on "starting"
                        self.app.logger.exception("App %s failed to start unexpectedly", site_id)
                        self._set_site_state(
                            get_db(), site_id, "error", "container", None,
                            f"Unexpected error while starting: {exc}",
                        )
            finally:
                lock.release()

        threading.Thread(target=worker, name=f"webmanager-app-{site_id}", daemon=True).start()
        return True

    def app_public_url(self, site) -> str:
        """The PUBLIC_URL an app gets when it starts now: its main address with
        WEBMANAGER_SITE_PUBLIC_SCHEME ("" when it has no address)."""
        hostname = site_hostname(get_db(), site)
        return f"{self.app.config['SITE_PUBLIC_SCHEME']}://{hostname}" if hostname else ""

    def _app_env(self, site, manifest):
        stored = app_support.decrypt_env(site["app_env"], self.app.config["SECRET_KEY"])
        return app_support.effective_env(
            manifest, stored, app_id=site["id"], public_url=self.app_public_url(site)
        )

    @staticmethod
    def _app_folder_is_its_own(database, site) -> bool:
        """Whether the folder an app is built from really is inside its own
        checkout. A repository can turn the folder into a symlink after the
        app was added; building it would then read (and loosen the file modes
        of) whatever it points at, such as another person's checkout."""
        repository = database.execute(
            "SELECT local_path FROM repositories WHERE id = ?", (site["repository_id"],)
        ).fetchone()
        if repository is None or not repository["local_path"]:
            return True
        try:
            root = Path(repository["local_path"]).resolve()
            folder = Path(site["document_root"]).resolve()
        except (OSError, RuntimeError):
            return False
        return folder == root or root in folder.parents

    def _start_app(self, site_id: int, force: bool = False, rebuild: bool = False):
        database = get_db()
        site = database.execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
        if site is None:
            raise RuntimeErrorDetail("Site not found.")

        def fail(message):
            self._set_site_state(database, site_id, "error", "container", None, message)
            try:
                with self._nginx_lock:
                    self._write_all_nginx_configs(database)
                    if self.nginx_binary:
                        self._reload_nginx()
            except RuntimeErrorDetail:
                pass
            raise RuntimeErrorDetail(message)

        runtime = self.container_runtime
        if runtime is None or not self.nginx_binary:
            fail(self.apps_status()[1])
        if not site_hostnames(database, site):
            fail("Apps need a public domain. Choose one in Settings.")
        if not self._app_folder_is_its_own(database, site):
            fail(
                "This app's folder is a link to somewhere outside its repository, which isn't "
                "allowed. Make it a real folder in the repository."
            )
        try:
            manifest = app_support.load_manifest(
                Path(site["document_root"]), self.app.config["APP_DEFAULT_MEMORY_MB"]
            )
            env, missing = self._app_env(site, manifest)
        except app_support.AppError as exc:
            fail(str(exc))
        if missing:
            fail(f"Set these required variables first: {', '.join(missing)}.")

        commit = database.execute(
            "SELECT current_commit FROM repositories WHERE id = ?", (site["repository_id"],)
        ).fetchone()["current_commit"]
        owner = app_limits.owner_caps(database, site["user_id"], self.app.config)
        limits = app_limits.effective(site, self.app.config, manifest["memory_mb"], owner)
        image = runtime.image_name(site_id, (commit or "manual")[:12])
        name = runtime.container_name(site_id)
        previous_name = runtime.container_name(site_id, "-previous")
        log_path = Path(self.app.config["LOG_ROOT"]) / f"site-{site_id}.log"
        rolled_back = False
        restore_error = None
        try:
            if rebuild or not runtime.image_exists(image):
                runtime.build(site_id, Path(site["document_root"]), (commit or "manual")[:12], log_path)
            digest = app_support.config_hash(image, env, site["port"])
            current = runtime.inspect(name)
            already_running = (
                current is not None
                and current["State"]["Status"] == "running"
                and self._is_current_container(runtime, current, image, env, site["port"], digest)
            )
            if already_running and not force:
                # Limits are not part of what makes a container "the same":
                # a change is applied to the running container, no restart.
                actual = runtime.limits_of(current)
                wanted = (limits["memory_mb"], round(limits["cpus"], 2), limits["pids"])
                if actual != wanted:
                    try:
                        runtime.update_limits(
                            name,
                            memory_mb=limits["memory_mb"],
                            cpus=limits["cpus"],
                            pids_limit=limits["pids"],
                        )
                    except app_support.AppError:
                        already_running = False  # replace it with one that has them
            if force or not already_running:
                # Pick up a limit saved while this was building.
                fresh = database.execute(
                    "SELECT app_memory_mb, app_cpus, app_pids FROM sites WHERE id = ?", (site_id,)
                ).fetchone()
                if fresh is not None:
                    limits = app_limits.effective(fresh, self.app.config, manifest["memory_mb"], owner)
                runtime.remove(previous_name)
                previous = None
                if current is not None:
                    runtime.backup_data(
                        name, Path(self.app.instance_path) / "app-backups" / str(site_id)
                    )
                    runtime.stop(name)
                    runtime.rename(name, previous_name)
                    previous = previous_name
                runtime.run(
                    site_id=site_id,
                    image=image,
                    name=name,
                    host_port=site["port"],
                    env=env,
                    memory_mb=limits["memory_mb"],
                    cpus=limits["cpus"],
                    config_hash=digest,
                    pids_limit=limits["pids"],
                )
                healthy, message = app_support.wait_until_healthy(
                    site["port"],
                    manifest["health"],
                    timeout=self.app.config["APP_START_TIMEOUT"],
                    is_running=lambda: runtime.status(name) == "running",
                )
                if not healthy:
                    logs = runtime.logs(name, 30)
                    runtime.remove(name)
                    which = "The new version" if previous else "The app"
                    detail = f"{which} didn't pass its health check: {message}.\n{logs[-1500:]}"
                    if not previous:
                        raise app_support.AppError(detail)
                    runtime.rename(previous, name)
                    runtime.start(name)
                    rolled_back = True
                    restore_error = detail + "\nThe previous version was restored and is still running."
                elif previous:
                    runtime.remove(previous)
                if not rolled_back:
                    runtime.remove_images(site_id, keep=image)
        except app_support.AppError as exc:
            fail(str(exc))

        with self._activating_site(site_id):
            try:
                with self._nginx_lock:
                    self._write_all_nginx_configs(database, activating_site_id=site_id)
                    self._reload_nginx()
            except RuntimeErrorDetail as exc:
                fail(str(exc))
            # "nginx -s reload" returns before the new workers take over; give
            # them a moment so "Running" is only shown once the app is reachable.
            time.sleep(0.5)
            # After a rollback the old version is serving again, so the site is
            # running, but the failed update is kept as last_error for the owner.
            self._set_site_state(database, site_id, "running", "container", None, restore_error)
        if rolled_back:
            raise RuntimeErrorDetail(restore_error)
        return "container"

    @staticmethod
    def _is_current_container(runtime, info, image, env, host_port, digest) -> bool:
        """Is this running container the one these settings describe?"""
        label = info["Config"]["Labels"].get("webmanager.config")
        if label == digest:
            return True
        # Containers made before limits left the hash carry the old label: it
        # still matches when it was made from the limits the container has now.
        memory_mb, cpus, _pids = runtime.limits_of(info)
        if memory_mb is None or cpus is None:
            return False
        return label == app_support.legacy_config_hash(image, env, memory_mb, cpus, host_port)

    def apply_app_limits(self, site_id: int) -> str:
        """Put an app's saved memory/CPU/process limits into effect now.

        Returns "applied" (changed on the running container, no restart),
        "restarting" (the runtime couldn't change it live, so the container is
        being replaced), "saved" (not running: used the next time it starts) or
        "busy" (it is building or starting and will pick them up)."""
        database = get_db()
        site = database.execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
        runtime = self.container_runtime
        if site is None or runtime is None:
            return "saved"
        lock = self._app_lock(site_id)
        if not lock.acquire(blocking=False):
            return "busy"
        released = False
        try:
            name = runtime.container_name(site_id)
            info = runtime.inspect(name, timeout=PAGE_CALL_TIMEOUT)
            if info is None or info["State"]["Status"] != "running":
                return "saved"
            limits = app_limits.effective(
                site, self.app.config, app_limits.manifest_memory(site, self.app.config),
                app_limits.owner_caps(database, site["user_id"], self.app.config),
            )
            try:
                runtime.update_limits(
                    name,
                    memory_mb=limits["memory_mb"],
                    cpus=limits["cpus"],
                    pids_limit=limits["pids"],
                )
            except app_support.AppError as exc:
                self.app.logger.warning(
                    "App %s: could not change limits on the running container (%s); replacing it.",
                    site_id, exc,
                )
                lock.release()
                released = True
                self.start_app_async(site_id, force=True)
                return "restarting"
            return "applied"
        finally:
            if not released:
                lock.release()

    def _stop_app(self, site):
        database = get_db()
        runtime = self.container_runtime
        lock = self._app_lock(site["id"])
        # Don't hang the request behind a long build; ask to retry instead.
        if not lock.acquire(timeout=5):
            raise RuntimeErrorDetail(
                "The app is still building or starting. Try again when that finishes."
            )
        try:
            if runtime is not None:
                try:
                    runtime.stop(runtime.container_name(site["id"]))
                except app_support.AppError as exc:
                    raise RuntimeErrorDetail(f"Could not stop the app container: {exc}") from exc
            self._set_site_state(database, site["id"], "stopped", None, None, None)
            try:
                with self._nginx_lock:
                    self._write_all_nginx_configs(database)
                    if self.nginx_binary:
                        self._reload_nginx()
            except RuntimeErrorDetail:
                pass
        finally:
            lock.release()

    def remove_app(self, site, delete_data: bool):
        runtime = self.container_runtime
        if runtime is None:
            return
        for name in (
            runtime.container_name(site["id"]),
            runtime.container_name(site["id"], "-previous"),
        ):
            runtime.remove(name)
        runtime.remove_images(site["id"])
        if delete_data:
            runtime.remove_volume(site["id"])
            shutil.rmtree(
                Path(self.app.instance_path) / "app-backups" / str(site["id"]),
                ignore_errors=True,
            )

    def app_details(self, site):
        """Container status and recent logs for the app page."""
        runtime = self.container_runtime
        if runtime is None:
            return {"available": False, "status": None, "logs": "", "message": self.apps_status()[1]}
        name = runtime.container_name(site["id"])
        info = runtime.inspect(name, timeout=PAGE_CALL_TIMEOUT)
        running = info is not None and info["State"]["Status"] == "running"
        backups = sorted(
            (Path(self.app.instance_path) / "app-backups" / str(site["id"])).glob("data-*.tar"),
            reverse=True,
        )
        # What the running container was really given, against what it
        # would get now (the scheme or its address may have changed since).
        started_with = _container_env_value(info, "PUBLIC_URL") if running else None
        public_url_now = self.app_public_url(site)
        return {
            "available": True,
            "public_url": started_with,
            "public_url_now": public_url_now,
            "public_url_stale": started_with is not None and started_with != public_url_now,
            "status": info["State"]["Status"] if info else None,
            "started_at": info["State"].get("StartedAt") if info else None,
            "restarts": info.get("RestartCount") if info else None,
            "image": info["Config"]["Image"] if info else None,
            "logs": runtime.logs(name, 200, timeout=PAGE_CALL_TIMEOUT) if info else "",
            "volume": runtime.volume_name(site["id"]),
            "backups": [backup.name for backup in backups],
            "stats": self.usage.latest().get(name) if running else None,
        }

    def app_status(self, site) -> dict:
        """Cheap container status/usage snapshot for the app page's 2-second
        poll — unlike app_details(), it skips fetching logs and backups."""
        runtime = self.container_runtime
        if runtime is None:
            return {"status": None, "restarts": None, "stats": None}
        name = runtime.container_name(site["id"])
        info = runtime.inspect(name, timeout=PAGE_CALL_TIMEOUT)
        running = info is not None and info["State"]["Status"] == "running"
        return {
            "status": info["State"]["Status"] if info else None,
            "restarts": info.get("RestartCount") if info else None,
            "stats": self.usage.latest().get(name) if running else None,
        }

    def stats_for_sites(self, site_ids: list[int]) -> dict[int, dict]:
        """Latest CPU/memory/network reading for each of these apps that has
        one. Returns at once: readings come from the background sampler, so
        the first view after a quiet spell shows none until it has taken one."""
        runtime = self.container_runtime
        if runtime is None or not site_ids:
            return {}
        readings = self.usage.latest()
        return {
            site_id: readings[name]
            for site_id in site_ids
            if (name := runtime.container_name(site_id)) in readings
        }

    @property
    def nginx_binary(self):
        configured = self.app.config["NGINX_BINARY"]
        return shutil.which(configured) or (configured if Path(configured).is_file() else None)

    def restore_sites(self, include_apps: bool = True):
        with self.app.app_context():
            database = get_db()
            sites = database.execute(
                "SELECT * FROM sites WHERE status IN ('running', 'starting')"
                " OR (kind = 'app' AND status = 'error')"
            ).fetchall()
            static_sites = []
            for site in sites:
                if site["kind"] == "app":
                    # An app in "error" failed to start while it was meant to
                    # run (stopping one sets "stopped"), often for a passing
                    # reason such as no network during an image build after a
                    # failover; try it again rather than leave it down.
                    if not include_apps:
                        # A data replica: apps stay stopped until it's
                        # promoted, so nothing writes to data the next
                        # sync round is about to overwrite.
                        continue
                    # Usually instant (container already running with the same
                    # config), but may need a build, so don't block startup.
                    self.start_app_async(site["id"])
                    continue
                static_sites.append(site)
            if not static_sites and not include_apps:
                # A replica after a sync with nothing left running: if the last
                # site was just stopped on the primary, stop serving it here
                # too (its config would otherwise stay in place forever).
                if self._serves_a_site_that_is_not_running(database):
                    self.restore_gateway()
                return
            static_sites = self._restore_static_sites_together(database, static_sites)
            for site in static_sites:
                try:
                    self.start_site(site["id"])
                except RuntimeErrorDetail:
                    continue

    def _serves_a_site_that_is_not_running(self, database) -> bool:
        if not self.nginx_binary:
            return False
        running = {
            str(row["id"])
            for row in database.execute("SELECT id FROM sites WHERE status = 'running'")
        }
        config_dir = Path(self.app.config["NGINX_ROOT"]) / "conf.d"
        return any(
            not path.name.endswith(".paused.conf") and path.name.split("-", 1)[0] not in running
            for path in config_dir.glob("*.conf")
        )

    def _restore_static_sites_together(self, database, sites):
        """With Nginx, bring every running static site back with ONE config
        write and ONE reload instead of one per site (a replica does this after
        every data sync). Returns the sites that still need the one-by-one path:
        anything that isn't plainly 'running', or all of them if the combined
        attempt failed, so each gets its own precise error."""
        together = [site for site in sites if site["status"] == "running"]
        if not together or not self.nginx_binary:
            return sites
        remaining = [site for site in sites if site["status"] != "running"]
        try:
            with self._nginx_lock:
                self._write_all_nginx_configs(database)
                self._reload_nginx()
        except RuntimeErrorDetail:
            return sites
        for site in together:
            current = database.execute(
                "SELECT status FROM sites WHERE id = ?", (site["id"],)
            ).fetchone()
            if current is None or current["status"] != "running":
                continue  # its config was rejected; already marked as an error
            if site["runtime_backend"] == "builtin":
                self._stop_builtin(site["id"], site["runtime_pid"], site["port"])
            self._set_site_state(database, site["id"], "running", "nginx", None, None)
        return remaining

    def restore_gateway(self):
        if not self.nginx_binary:
            return
        with self.app.app_context():
            try:
                self.apply_nginx_configs()
            except RuntimeErrorDetail as exc:
                self.app.logger.error(
                    "Could not restore the managed Nginx gateway: %s",
                    exc,
                )

    def migrate_site_configs(self):
        gateway_port = self.app.config["SITE_GATEWAY_PORT"]
        with self.app.app_context():
            database = get_db()
            sites = database.execute("SELECT * FROM sites").fetchall()
            for site in sites:
                if site["kind"] == "app":
                    continue  # app configs are generated fresh on every write
                hostnames = site_hostnames(database, site)
                current = site["nginx_config"]
                upgraded = upgrade_legacy_site_config(current)
                if upgraded != current:
                    try:
                        validate_site_config(
                            upgraded,
                            site["document_root"],
                            site["port"],
                            hostnames,
                            gateway_port if hostnames else None,
                            strict=False,
                        )
                    except NginxConfigError:
                        upgraded = current
                if upgraded != current:
                    database.execute(
                        "UPDATE sites SET nginx_config = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (upgraded, site["id"]),
                    )
                if not hostnames:
                    continue
                routed = route_site_config(
                    upgraded,
                    site["port"],
                    hostnames,
                    gateway_port,
                )
                if routed != upgraded:
                    database.execute(
                        """
                        UPDATE sites
                        SET nginx_config = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        (routed, site["id"]),
                    )
            database.commit()

    def start_site(self, site_id: int):
        database = get_db()
        site = database.execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
        if site is None:
            raise RuntimeErrorDetail("Site not found.")
        if site["kind"] == "app":
            with self._app_lock(site_id):
                return self._start_app(site_id)

        if self.nginx_binary:
            if site["runtime_backend"] == "builtin":
                self._stop_builtin(site_id, site["runtime_pid"], site["port"])
            with self._activating_site(site_id):
                try:
                    with self._nginx_lock:
                        self._write_all_nginx_configs(database, activating_site_id=site_id)
                        self._reload_nginx()
                except RuntimeErrorDetail as exc:
                    self._set_site_state(database, site_id, "error", "nginx", None, str(exc))
                    try:
                        with self._nginx_lock:
                            self._write_all_nginx_configs(database)
                    except RuntimeErrorDetail:
                        pass
                    raise
                self._set_site_state(database, site_id, "running", "nginx", None, None)
            return "nginx"

        self._stop_builtin(site_id, site["runtime_pid"], site["port"])
        if not port_is_available(site["port"]):
            message = f"Port {site['port']} is already in use."
            self._set_site_state(database, site_id, "error", "builtin", None, message)
            raise RuntimeErrorDetail(message)

        log_path = Path(self.app.config["LOG_ROOT"]) / f"site-{site_id}.log"
        log_handle = log_path.open("a", encoding="utf-8")
        command = [
            sys.executable,
            "-m",
            "webmanager.site_server",
            "--root",
            site["document_root"],
            "--port",
            str(site["port"]),
            "--index",
            site["index_file"],
        ]
        if site["spa_fallback"]:
            command.append("--spa")

        kwargs = {
            "cwd": str(Path(self.app.root_path).parent),
            "stdin": subprocess.DEVNULL,
            "stdout": log_handle,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True

        try:
            try:
                process = subprocess.Popen(command, **kwargs)
            except OSError as exc:
                message = f"Could not launch the static server: {exc}"
                self._set_site_state(database, site_id, "error", "builtin", None, message)
                raise RuntimeErrorDetail(message) from exc
        finally:
            log_handle.close()

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if process.poll() is not None:
                message = (
                    f"Static server exited with code {process.returncode}. "
                    f"See {log_path}."
                )
                self._set_site_state(
                    database,
                    site_id,
                    "error",
                    "builtin",
                    None,
                    message,
                )
                raise RuntimeErrorDetail(message)
            try:
                with socket.create_connection(
                    ("127.0.0.1", site["port"]),
                    timeout=0.2,
                ):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            message = (
                f"Static server did not accept connections within 5 seconds. "
                f"See {log_path}."
            )
            self._set_site_state(
                database,
                site_id,
                "error",
                "builtin",
                None,
                message,
            )
            raise RuntimeErrorDetail(message)

        self.processes[site_id] = process
        self._set_site_state(database, site_id, "running", "builtin", process.pid, None)
        return "builtin"

    def stop_site(self, site_id: int):
        database = get_db()
        site = database.execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
        if site is None:
            raise RuntimeErrorDetail("Site not found.")
        if site["kind"] == "app":
            return self._stop_app(site)

        if site["runtime_backend"] == "nginx" and self.nginx_binary:
            database.execute(
                """
                UPDATE sites
                SET status = 'stopped', runtime_backend = NULL, runtime_pid = NULL,
                    last_error = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (site_id,),
            )
            try:
                with self._nginx_lock:
                    self._write_all_nginx_configs(database)
                    # Graceful reload, never a stop/start: the dashboard itself is
                    # often proxied through this Nginx, and a hard stop would cut
                    # off the very request that asked to stop the site (502).
                    self._reload_nginx()
            except RuntimeErrorDetail:
                database.rollback()
                try:
                    with self._nginx_lock:
                        self._write_all_nginx_configs(database)
                        self._reload_nginx()
                except RuntimeErrorDetail:
                    pass
                raise
            else:
                database.commit()
        else:
            self._stop_builtin(site_id, site["runtime_pid"], site["port"])
            self._set_site_state(database, site_id, "stopped", None, None, None)

    def restart_site(self, site_id: int):
        database = get_db()
        site = database.execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
        if site and site["kind"] == "app":
            with self._app_lock(site_id):
                return self._start_app(site_id, force=True)
        if site and site["runtime_backend"] == "builtin":
            self._stop_builtin(site_id, site["runtime_pid"], site["port"])
        return self.start_site(site_id)

    def validate_nginx(self, activating_site_id=None):
        if not self.nginx_binary:
            return False, "Nginx is not installed; syntax validation is unavailable."
        database = get_db()
        try:
            with self._nginx_lock:
                self._write_all_nginx_configs(database, activating_site_id=activating_site_id)
                self._run_nginx(("-t",))
        except RuntimeErrorDetail as exc:
            return False, str(exc)
        return True, "Nginx configuration is valid."

    def sync_nginx_configs(self):
        with self._nginx_lock:
            self._write_all_nginx_configs(get_db())

    def apply_nginx_configs(self):
        with self._nginx_lock:
            self._write_all_nginx_configs(get_db())
            self._reload_nginx()

    def _set_site_state(self, database, site_id, status, backend, pid, error):
        database.execute(
            """
            UPDATE sites
            SET status = ?, runtime_backend = ?, runtime_pid = ?, last_error = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (status, backend, pid, error, site_id),
        )
        database.commit()

    def _stop_builtin(self, site_id: int, stored_pid: int | None = None, port: int | None = None):
        process = self.processes.pop(site_id, None)
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            return

        if stored_pid and self._is_builtin_process(stored_pid, port):
            try:
                if os.name == "nt":
                    subprocess.run(
                        ("taskkill", "/PID", str(stored_pid), "/T", "/F"),
                        capture_output=True,
                        timeout=10,
                        check=False,
                    )
                else:
                    os.kill(stored_pid, 15)
            except (OSError, subprocess.TimeoutExpired):
                pass

    def _is_builtin_process(self, pid: int, port: int | None) -> bool:
        if pid <= 1:
            return False
        if os.name == "nt":
            return True

        command_path = Path(f"/proc/{pid}/cmdline")
        try:
            command = command_path.read_bytes().replace(b"\0", b" ").decode("utf-8", errors="replace")
        except OSError:
            return False

        if "webmanager.site_server" not in command:
            return False
        return port is None or f"--port {port}" in command

    @staticmethod
    def _has_content(site) -> bool:
        if site["kind"] == "app":
            return True
        root = Path(site["document_root"])
        return root.is_dir() and (root / site["index_file"]).is_file()

    def _write_all_nginx_configs(self, database, activating_site_id=None):
        with self._nginx_lock:
            self._write_all_nginx_configs_locked(database, activating_site_id)

    def _write_all_nginx_configs_locked(self, database, activating_site_id=None):
        # A host without IPv6 can't open [::1]; Nginx would refuse to start.
        # Each file is replaced in one step (never half-written for a reload)
        # and ends up WebManager's own, even if something running as root
        # left a root-owned copy that this user couldn't open for writing.
        if ipv6_loopback_available():
            def emit(path, text):
                write_managed_file(path, text)
        else:
            def emit(path, text):
                write_managed_file(path, drop_ipv6_listeners(text))
        try:
            root = Path(self.app.config["NGINX_ROOT"])
            config_dir = root / "conf.d"
            ensure_directory(config_dir)
            for directory in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"):
                ensure_directory(root / "temp" / directory)
            remove_stale_temporary_files(config_dir)
            remove_stale_temporary_files(root)

            # Running sites, plus every site some thread is starting right now
            # (it isn't marked running yet, but its config must stay).
            activating = set(self._activating)
            if activating_site_id:
                activating.add(activating_site_id)
            placeholders = ",".join("?" * len(activating)) or "-1"
            active = database.execute(
                f"SELECT * FROM sites WHERE status = 'running' OR id IN ({placeholders})",
                tuple(activating),
            ).fetchall()
            # A site whose folder or index page has gone (a forced update
            # removed it, a checkout was deleted) would answer every request
            # with a bare 500. It gets the "temporarily unavailable" page
            # instead; its own page says what is missing.
            active = [
                site for site in active
                if site["id"] in activating or self._has_content(site)
            ]
            expected_configs = {
                f"{site['id']}-{site['slug']}.conf"
                for site in active
            }
            gateway_port = self.app.config["SITE_GATEWAY_PORT"]
            active_ids = {site["id"] for site in active}
            active_hostnames = set()
            for site in active:
                active_hostnames.update(site_hostnames(database, site))
            paused_configs = {}
            for site in database.execute("SELECT * FROM sites").fetchall():
                if site["id"] in active_ids:
                    continue
                # Stopped sites keep their addresses with a friendly
                # "temporarily unavailable" page instead of a bare 404.
                names = [
                    name
                    for name in site_hostnames(database, site)
                    if name not in active_hostnames
                ]
                try:
                    placeholder = build_paused_site_config(names, gateway_port)
                except NginxConfigError:
                    continue
                if placeholder:
                    filename = f"{site['id']}-{site['slug']}.paused.conf"
                    paused_configs[filename] = placeholder
                    active_hostnames.update(names)
            expected_configs.update(paused_configs)

            for old_config in config_dir.glob("*.conf"):
                if old_config.name not in expected_configs:
                    old_config.unlink()

            for site in active:
                if site["kind"] == "app":
                    try:
                        config = build_app_config(
                            site["name"],
                            site["port"],
                            site_hostnames(database, site),
                            self.app.config["SITE_GATEWAY_PORT"],
                        )
                    except NginxConfigError as exc:
                        if site["id"] == activating_site_id:
                            raise RuntimeErrorDetail(str(exc)) from exc
                        self.app.logger.error("App %s config: %s", site["id"], exc)
                        continue
                    emit(config_dir / f"{site['id']}-{site['slug']}.conf", config)
                    continue
                site_config = site["nginx_config"]
                try:
                    hostnames = site_hostnames(database, site)
                    gateway_port = (
                        self.app.config["SITE_GATEWAY_PORT"] if hostnames else None
                    )
                    if hostnames:
                        # A config copied from another server (a replica's
                        # mirror) names that server's gateway port; point it
                        # at ours. A no-op for a config already routed here.
                        site_config = route_site_config(
                            site_config, site["port"], hostnames, gateway_port
                        )
                    # Stored configs get the older deny-list check, so an
                    # update never takes a running site offline; every save
                    # in the editor gets the strict allow list.
                    validate_site_config(
                        site_config,
                        site["document_root"],
                        site["port"],
                        hostnames,
                        gateway_port,
                        strict=False,
                    )
                    try:
                        validate_site_config(
                            site_config,
                            site["document_root"],
                            site["port"],
                            hostnames,
                            gateway_port,
                        )
                    except NginxConfigError as strict_exc:
                        self.app.logger.warning(
                            "%s keeps an Nginx config saved before the directive allow list: %s "
                            "It still runs, but the next save in the config editor must pass.",
                            site["name"],
                            strict_exc,
                        )
                except NginxConfigError as exc:
                    message = f"{site['name']} has an unsafe Nginx config: {exc}"
                    if site["id"] == activating_site_id:
                        raise RuntimeErrorDetail(message) from exc
                    # Never let one bad config take every other site offline.
                    self.app.logger.error(message)
                    (config_dir / f"{site['id']}-{site['slug']}.conf").unlink(missing_ok=True)
                    database.execute(
                        """
                        UPDATE sites SET status = 'error', runtime_backend = NULL,
                            last_error = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        (f"{message}. Open Settings and save to regenerate a safe config.", site["id"]),
                    )
                    database.commit()
                    try:
                        placeholder = build_paused_site_config(hostnames, gateway_port)
                    except NginxConfigError:
                        placeholder = ""
                    if placeholder:
                        emit(config_dir / f"{site['id']}-{site['slug']}.paused.conf", placeholder)
                    continue
                path = config_dir / f"{site['id']}-{site['slug']}.conf"
                emit(path, site_config)

            for filename, placeholder in paused_configs.items():
                emit(config_dir / filename, placeholder)

            from . import server_aliases

            manager = self.app.extensions.get("replication_manager")
            own_names, replica_routes = server_aliases.nginx_plan(
                database, bool(manager is not None and manager.is_replica)
            )
            emit(
                root / "nginx.conf",
                build_main_config(
                    root,
                    config_dir,
                    self.app.config["SITE_GATEWAY_PORT"]
                    if (
                        database.execute("SELECT 1 FROM domains LIMIT 1").fetchone()
                        or database.execute(
                            "SELECT 1 FROM dashboard_domains LIMIT 1"
                        ).fetchone()
                    )
                    else None,
                    tuple(
                        row["name"]
                        for row in database.execute(
                            """
                            SELECT name FROM dashboard_domains
                            ORDER BY is_primary DESC, name COLLATE NOCASE
                            """
                        ).fetchall()
                    ) + tuple(own_names),
                    self.app.config["PORT"],
                    tuple(replica_routes),
                ),
            )
        except OSError as exc:
            raise RuntimeErrorDetail(f"Could not write the managed Nginx configuration: {exc}") from exc

    def _run_nginx(self, arguments):
        root = Path(self.app.config["NGINX_ROOT"]).resolve()
        command = [
            str(self.nginx_binary),
            "-p",
            f"{root}{os.sep}",
            "-c",
            "nginx.conf",
            *arguments,
        ]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except FileNotFoundError as exc:
            raise RuntimeErrorDetail("Nginx is no longer available on PATH.") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeErrorDetail("Nginx did not respond within 30 seconds.") from exc
        except OSError as exc:
            raise RuntimeErrorDetail(f"Could not run Nginx: {exc}") from exc
        if result.returncode != 0:
            raise RuntimeErrorDetail(_tidy_nginx_output(result.stderr or result.stdout) or "Nginx command failed.")
        return result

    def _reload_nginx(self):
        with self._nginx_lock:
            root = Path(self.app.config["NGINX_ROOT"])
            self._run_nginx(("-t",))
            pid_file = root / "nginx.pid"
            if self._nginx_is_running(pid_file):
                self._run_nginx(("-s", "reload"))
                return
            pid_file.unlink(missing_ok=True)
            try:
                self._run_nginx(())
            except RuntimeErrorDetail as exc:
                if "Address already in use" not in str(exc):
                    raise
                # An Nginx started a moment ago may not have written its pid
                # file yet: it is running, so reload it instead.
                if self._wait_for_nginx(pid_file):
                    self._run_nginx(("-s", "reload"))
                    return
                raise RuntimeErrorDetail(
                    f"{exc} Another program holds that port, often an earlier copy of "
                    "WebManager's own web server; restarting WebManager on the server clears it. "
                    "Tell an administrator if it keeps happening."
                ) from exc
            # Nginx writes its pid file just after this returns; wait for it so
            # the next change reloads this Nginx instead of starting another.
            self._wait_for_nginx(pid_file)

    def _wait_for_nginx(self, pid_file: Path) -> bool:
        deadline = time.monotonic() + float(self.app.config.get("NGINX_START_WAIT_SECONDS", 3))
        while time.monotonic() < deadline:
            if self._nginx_is_running(pid_file):
                return True
            time.sleep(0.05)
        return False

    def _restart_nginx(self):
        with self._nginx_lock:
            self._restart_nginx_locked()

    def _restart_nginx_locked(self):
        root = Path(self.app.config["NGINX_ROOT"])
        pid_file = root / "nginx.pid"
        self._run_nginx(("-t",))
        if self._nginx_is_running(pid_file):
            # "quit" lets in-flight requests finish, unlike "stop".
            self._run_nginx(("-s", "quit"))
            deadline = time.monotonic() + 10
            while self._nginx_is_running(pid_file) and time.monotonic() < deadline:
                time.sleep(0.1)
            if self._nginx_is_running(pid_file):
                raise RuntimeErrorDetail(
                    "Managed Nginx did not stop within 10 seconds."
                )
        pid_file.unlink(missing_ok=True)
        self._run_nginx(())

    def _nginx_is_running(self, pid_file: Path) -> bool:
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return False
        if pid <= 1:
            return False
        try:
            os.kill(pid, 0)
        except OSError:
            return False

        if os.name != "nt":
            command_path = Path(f"/proc/{pid}/cmdline")
            try:
                command = command_path.read_bytes().replace(b"\0", b" ")
            except OSError:
                return False
            if b"nginx" not in command:
                return False
        return True
