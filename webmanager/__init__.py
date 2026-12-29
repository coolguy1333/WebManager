import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, render_template, request, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

from . import (
    accounts, activity, admin, auth, backups, config_sync, data_replication, db, deployments, domains, github, hooks, mesh, sharing,
    cloudflare, feedback, mcp, mcp_oauth, notifications, replication, status_api, watchdog,
)
from . import managed_files
from .data_replication import DataReplicationManager
from .repository_refresh import RepositoryRefreshManager
from .replication import ReplicationError, ReplicationManager
from .services import RuntimeManager


class StartupError(RuntimeError):
    """A configuration problem WebManager reports plainly (run.py prints just
    the message instead of a traceback)."""


DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)


def _env_flag(name: str, default: str = "") -> bool:
    return os.environ.get(name, default).lower() in {"1", "true", "yes", "on"}


def _optional_number(name: str, kind):
    """A number from the environment, or None when it is empty or not a
    number (the setting is then left to WebManager)."""
    try:
        return kind(os.environ.get(name, "").strip())
    except ValueError:
        return None


_LICENSE = Path(__file__).resolve().parent.parent / "LICENSE"
# Where the footer's version links to.
PROJECT_URL = "https://github.com/coolguy1333/WebManager"


def license_text() -> str:
    try:
        return _LICENSE.read_text(encoding="utf-8")
    except OSError:
        return "The license file isn't included in this installation."


def license_notice() -> str:
    """"© 2026 Name" from the LICENSE's copyright line (without its contact
    details), or ""."""
    import re

    match = re.search(r"Copyright \(c\)\s*(\d{4}(?:\s*[-–]\s*\d{4})?)\s+([^<(\n]+)", license_text())
    return f"© {match.group(1)} {match.group(2).strip()}" if match else ""


def _load_or_create_secret(instance_path: Path) -> str:
    secret_path = instance_path / "secret.key"
    if secret_path.exists():
        return secret_path.read_text(encoding="utf-8").strip()

    secret = secrets.token_hex(32)
    secret_path.write_text(secret, encoding="utf-8")
    if os.name != "nt":
        secret_path.chmod(0o600)
    return secret


def create_app(test_config=None):
    default_instance_path = Path(__file__).resolve().parent.parent / "instance"
    configured_instance_path = (
        (test_config or {}).get("INSTANCE_PATH")
        or os.environ.get("WEBMANAGER_DATA_DIR")
        or default_instance_path
    )
    instance_path = Path(configured_instance_path).expanduser().resolve()
    app = Flask(
        __name__,
        instance_relative_config=True,
        instance_path=str(instance_path),
    )
    instance_path = Path(app.instance_path)
    instance_path.mkdir(parents=True, exist_ok=True)

    app.config.from_mapping(
        SECRET_KEY=None,
        DATABASE=str(instance_path / "webmanager.sqlite3"),
        REPOSITORY_ROOT=str(instance_path / "repositories"),
        NGINX_ROOT=str(instance_path / "nginx"),
        LOG_ROOT=str(instance_path / "logs"),
        HOST=os.environ.get("WEBMANAGER_HOST", "127.0.0.1"),
        PORT=int(os.environ.get("WEBMANAGER_PORT", "5000")),
        DEBUG=_env_flag("WEBMANAGER_DEBUG"),
        SITE_PORT_MIN=int(os.environ.get("WEBMANAGER_SITE_PORT_MIN", "8100")),
        SITE_PORT_MAX=int(os.environ.get("WEBMANAGER_SITE_PORT_MAX", "8999")),
        SITE_GATEWAY_PORT=int(os.environ.get("WEBMANAGER_SITE_GATEWAY_PORT", "8090")),
        SITE_BASE_DOMAIN=os.environ.get("WEBMANAGER_SITE_BASE_DOMAIN", "").strip().lower(),
        SITE_PUBLIC_SCHEME=os.environ.get("WEBMANAGER_SITE_PUBLIC_SCHEME", "http").strip().lower(),
        NGINX_BINARY=os.environ.get("WEBMANAGER_NGINX_BINARY", "nginx"),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=_env_flag("WEBMANAGER_SESSION_COOKIE_SECURE"),
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        TRUST_PROXY=_env_flag("WEBMANAGER_TRUST_PROXY"),
        GOOGLE_CLIENT_ID=os.environ.get("WEBMANAGER_GOOGLE_CLIENT_ID", "").strip(),
        GOOGLE_CLIENT_SECRET=os.environ.get("WEBMANAGER_GOOGLE_CLIENT_SECRET", "").strip(),
        GOOGLE_REDIRECT_URI=os.environ.get("WEBMANAGER_GOOGLE_REDIRECT_URI", "").strip(),
        GOOGLE_ALLOWED_DOMAINS=os.environ.get("WEBMANAGER_GOOGLE_ALLOWED_DOMAINS", "").strip(),
        GOOGLE_ALLOWED_EMAILS=os.environ.get("WEBMANAGER_GOOGLE_ALLOWED_EMAILS", "").strip(),
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
        APPS_ENABLED=_env_flag("WEBMANAGER_APPS_ENABLED"),
        # Lets a super admin turn app hosting on/off from the System page
        # (a root helper does it). 0 keeps it a shell-only decision.
        DASHBOARD_APP_CONTROL=_env_flag("WEBMANAGER_DASHBOARD_APP_CONTROL", "1"),
        DASHBOARD_SETTINGS=_env_flag("WEBMANAGER_DASHBOARD_SETTINGS", "1"),
        CONTAINER_RUNTIME=os.environ.get("WEBMANAGER_CONTAINER_RUNTIME", "").strip(),
        APP_DEFAULT_MEMORY_MB=int(os.environ.get("WEBMANAGER_APP_DEFAULT_MEMORY_MB", "256")),
        APP_CPUS=float(os.environ.get("WEBMANAGER_APP_CPUS", "0.5")),
        # The most an app's owner may give one app on its Resources page
        # (super admins can go up to what the machine has).
        APP_MAX_MEMORY_MB=int(os.environ.get("WEBMANAGER_APP_MAX_MEMORY_MB", "4096")),
        APP_MAX_CPUS=float(os.environ.get("WEBMANAGER_APP_MAX_CPUS", "2")),
        APP_START_TIMEOUT=int(os.environ.get("WEBMANAGER_APP_START_TIMEOUT", "60")),
        # What all image builds together may use. Empty: WebManager decides
        # (apps.default_build_limits). 0: no limit.
        APP_BUILD_MEMORY_MB=_optional_number("WEBMANAGER_APP_BUILD_MEMORY_MB", int),
        APP_BUILD_CPUS=_optional_number("WEBMANAGER_APP_BUILD_CPUS", float),
        # LAN Git servers (host names or IPv4 addresses, comma-separated) that
        # people who aren't super admins may use; other private addresses are refused.
        LAN_GIT_HOSTS=os.environ.get("WEBMANAGER_LAN_GIT_HOSTS", "").strip(),
        MAX_REPOSITORY_BYTES=int(os.environ.get("WEBMANAGER_MAX_REPOSITORY_MB", "1024")) * 1024 * 1024,
        AUTO_REFRESH_ENABLED=_env_flag("WEBMANAGER_AUTO_REFRESH_ENABLED", "1"),
        AUTO_REFRESH_POLL_SECONDS=int(
            os.environ.get("WEBMANAGER_AUTO_REFRESH_POLL_SECONDS", "30")
        ),
        PROGRAM_UPDATE_STATUS_FILE=os.environ.get(
            "WEBMANAGER_PROGRAM_UPDATE_STATUS_FILE",
            "/var/lib/webmanager-updater/status.json",
        ),
        PROGRAM_UPDATE_REQUEST_FILE=os.environ.get(
            "WEBMANAGER_PROGRAM_UPDATE_REQUEST_FILE",
            "/var/lib/webmanager-updater/requests/install.commit",
        ),
        PROGRAM_UPDATE_CHECK_REQUEST_FILE=os.environ.get(
            "WEBMANAGER_PROGRAM_UPDATE_CHECK_REQUEST_FILE",
            "/var/lib/webmanager-updater/requests/check",
        ),
        BACKUPS_ENABLED=_env_flag("WEBMANAGER_BACKUPS_ENABLED", "1"),
        BACKUP_KEEP=int(os.environ.get("WEBMANAGER_BACKUP_KEEP", "14")),
        WATCHDOG_ENABLED=_env_flag("WEBMANAGER_WATCHDOG_ENABLED", "1"),
        SETTINGS_FILE=os.environ.get("WEBMANAGER_SETTINGS_FILE", "/etc/webmanager/webmanager.env"),
        # Blank: next to the install-request file, where the updater looks.
        PROGRAM_UPDATE_AUTO_FILE=os.environ.get(
            "WEBMANAGER_PROGRAM_UPDATE_AUTO_FILE", ""
        ).strip(),
        UPDATE_REPOSITORY=os.environ.get("WEBMANAGER_UPDATE_REPOSITORY", "").strip(),
        UPDATE_BRANCH=os.environ.get("WEBMANAGER_UPDATE_BRANCH", "").strip(),
        MESH_PEERS=os.environ.get("WEBMANAGER_PEERS", "").strip(),
        MESH_TOKEN=os.environ.get("WEBMANAGER_PEER_TOKEN", "").strip(),
        REPLICA_OF=os.environ.get("WEBMANAGER_REPLICA_OF", "").strip().rstrip("/"),
        # The read-only status feed for monitors (/status/v1): off when empty.
        STATUS_TOKEN=os.environ.get("WEBMANAGER_STATUS_TOKEN", "").strip(),
        STATUS_ALLOW=os.environ.get("WEBMANAGER_STATUS_ALLOW", "").strip(),
        # The Claude connector (/mcp, with its own sign-in under
        # /oauth): 0 turns it off. Extra redirect addresses, comma-separated,
        # for a client that isn't Claude's own site or on your own computer.
        MCP_ENABLED=_env_flag("WEBMANAGER_MCP_ENABLED", "1"),
        MCP_REDIRECT_ALLOWLIST=os.environ.get("WEBMANAGER_MCP_REDIRECT_ALLOWLIST", "").strip(),
    )

    if test_config:
        app.config.update(test_config)
    if not app.config["MESH_TOKEN"]:
        # Sharing switched on from the System page (no settings file edit).
        app.config["MESH_TOKEN"] = mesh.load_saved_token(app)
    if app.config["REPLICA_OF"] and replication.promoted_marker(app).exists():
        # This replica was promoted to primary (System page or
        # `sudo webmanager-promote`); that outlives restarts without anyone
        # editing the settings file. Joining a primary again clears it.
        app.config["PROMOTED_FROM"] = app.config["REPLICA_OF"]
        app.config["REPLICA_OF"] = ""

    site_domain = str(app.config["SITE_BASE_DOMAIN"]).strip().lower().rstrip(".")
    if site_domain and not DOMAIN_RE.fullmatch(site_domain):
        raise StartupError("WEBMANAGER_SITE_BASE_DOMAIN must be a valid DNS name.")
    app.config["SITE_BASE_DOMAIN"] = site_domain
    if app.config["SITE_PUBLIC_SCHEME"] not in {"http", "https"}:
        raise StartupError("WEBMANAGER_SITE_PUBLIC_SCHEME must be http or https.")
    from .security import insecure_cookie_reasons

    if app.config["GOOGLE_CLIENT_ID"] and app.config["GOOGLE_CLIENT_SECRET"] and not (
        app.config["GOOGLE_ALLOWED_EMAILS"].strip(" ,") or app.config["GOOGLE_ALLOWED_DOMAINS"].strip(" ,")
    ):
        app.logger.warning(
            "Google sign-in is on but WEBMANAGER_GOOGLE_ALLOWED_EMAILS and "
            "WEBMANAGER_GOOGLE_ALLOWED_DOMAINS are both empty: only accounts that "
            "already exist (or the first account on an empty database) can sign in. "
            "List who may sign in with: bash configure-google.sh"
        )
    for reason in insecure_cookie_reasons(app.config):
        app.logger.warning(
            "WEBMANAGER_SESSION_COOKIE_SECURE=0 but %s: sign-in cookies can be sent over "
            "plain http. Set WEBMANAGER_SESSION_COOKIE_SECURE=1 in "
            "/etc/webmanager/webmanager.env and restart.", reason,
        )

    if app.config["SITE_GATEWAY_PORT"] in range(
        app.config["SITE_PORT_MIN"],
        app.config["SITE_PORT_MAX"] + 1,
    ):
        raise StartupError(
            "WEBMANAGER_SITE_GATEWAY_PORT must be outside the site port range."
        )

    if app.config["REPLICA_OF"] and not app.config["MESH_TOKEN"]:
        raise StartupError(
            "WEBMANAGER_REPLICA_OF requires WEBMANAGER_PEER_TOKEN to be set "
            "(the same shared secret configured on the primary)."
        )

    if app.config["MESH_TOKEN"] and len(app.config["MESH_TOKEN"]) < mesh.MIN_TOKEN_LENGTH:
        message = (
            f"WEBMANAGER_PEER_TOKEN must be at least {mesh.MIN_TOKEN_LENGTH} characters "
            "(try: openssl rand -hex 24). Replication endpoints stay disabled until it is."
        )
        if app.config["REPLICA_OF"]:
            raise StartupError(message)
        app.logger.warning(message)

    if not app.config["SECRET_KEY"]:
        if app.config["REPLICA_OF"]:
            secret_path = instance_path / "secret.key"
            try:
                app.config["SECRET_KEY"] = replication.fetch_secret_key(
                    app.config["REPLICA_OF"], app.config["MESH_TOKEN"]
                )
            except ReplicationError as exc:
                if secret_path.exists():
                    # Already paired once before; keep working with the last
                    # known key until the primary is reachable again.
                    app.config["SECRET_KEY"] = secret_path.read_text(encoding="utf-8").strip()
                else:
                    raise StartupError(
                        "This is a new replica (WEBMANAGER_REPLICA_OF is set) and its "
                        f"primary could not be reached to fetch the shared secret key: {exc} "
                        "The primary must be reachable the first time a replica starts."
                    ) from exc
            else:
                secret_path.write_text(app.config["SECRET_KEY"], encoding="utf-8")
                if os.name != "nt":
                    secret_path.chmod(0o600)
        else:
            app.config["SECRET_KEY"] = _load_or_create_secret(instance_path)

    from .security import session_cookie_name

    app.config["SESSION_COOKIE_NAME"] = session_cookie_name(app.config["SESSION_COOKIE_SECURE"])

    if app.config["TRUST_PROXY"]:
        # Only the client address and scheme come from the local Nginx. The
        # host is always the request's own Host header (Nginx sets it), never
        # X-Forwarded-Host, which a client or a forwarding peer could choose.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=0)

    for key in ("REPOSITORY_ROOT", "NGINX_ROOT", "LOG_ROOT"):
        managed_files.ensure_directory(app.config[key])

    db.init_app(app)
    auth.init_app(app)
    app.register_blueprint(auth.bp)
    app.register_blueprint(deployments.bp)
    app.register_blueprint(admin.bp)
    app.register_blueprint(mesh.bp)
    app.register_blueprint(hooks.bp)
    activity.register(app)
    app.register_blueprint(replication.bp)
    app.register_blueprint(data_replication.bp)
    app.register_blueprint(config_sync.bp)
    app.register_blueprint(github.bp)
    app.register_blueprint(sharing.bp)
    app.register_blueprint(feedback.bp)
    app.register_blueprint(accounts.bp)
    app.register_blueprint(accounts.callback_bp)
    app.register_blueprint(status_api.bp)
    app.register_blueprint(mcp_oauth.bp)
    app.register_blueprint(mcp.bp)
    replication_manager = ReplicationManager(app, app.config["REPLICA_OF"], app.config["MESH_TOKEN"])
    app.extensions["replication_manager"] = replication_manager
    data_replication_manager = DataReplicationManager(app, app.config["REPLICA_OF"], app.config["MESH_TOKEN"])
    app.extensions["data_replication_manager"] = data_replication_manager
    config_sync_manager = config_sync.ConfigSyncManager(app, app.config["REPLICA_OF"], app.config["MESH_TOKEN"])
    app.extensions["config_sync_manager"] = config_sync_manager
    replication.register_write_forwarding(app)

    @app.after_request
    def _cloudflare_follows_changes(response):
        """A saved change to sites, aliases or domains: ask the Cloudflare
        worker to sync soon (it never makes the request wait)."""
        if request.method == "POST" and response.status_code < 400 and request.blueprint in (
            "deployments", "admin"
        ):
            cloudflare.request_sync(app)
        return response

    @app.template_filter("ago")
    def relative_time(value):
        """Render stored UTC timestamps ("YYYY-MM-DD HH:MM:SS") as relative text."""
        if not value:
            return ""
        try:
            moment = datetime.fromisoformat(str(value).removesuffix(" UTC").replace("Z", ""))
        except ValueError:
            return str(value)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        seconds = int((datetime.now(timezone.utc) - moment).total_seconds())
        future = seconds < 0
        seconds = abs(seconds)
        for limit, size, unit in (
            (60, 1, "second"),
            (3600, 60, "minute"),
            (86400, 3600, "hour"),
            (86400 * 30, 86400, "day"),
            (86400 * 365, 86400 * 30, "month"),
        ):
            if seconds < limit:
                amount = max(1, seconds // size) if unit != "second" else seconds
                break
        else:
            amount, unit = seconds // (86400 * 365), "year"
        if unit == "second" and amount < 10:
            return "just now"
        label = f"{amount} {unit}{'' if amount == 1 else 's'}"
        return f"in {label}" if future else f"{label} ago"

    @app.context_processor
    def navigation_badges():
        from flask import g

        from .update_status import read_update_status

        user = getattr(g, "user", None)
        if user is None:
            return {"nav_badges": {}}
        try:
            database = db.get_db()
            if user["is_admin"]:
                pending = database.execute(
                    "SELECT COUNT(*) FROM repositories WHERE pending_commit IS NOT NULL"
                ).fetchone()[0]
            else:
                pending = database.execute(
                    "SELECT COUNT(*) FROM repositories WHERE pending_commit IS NOT NULL AND user_id = ?",
                    (user["id"],),
                ).fetchone()[0]
            system = bool(user["is_admin"]) and read_update_status().get("state") == "available"
        except Exception:  # never break page rendering over a badge
            return {"nav_badges": {}}
        return {"nav_badges": {"sources": pending, "system": system}}

    @app.context_processor
    def versioned_static_assets():
        def static_asset(filename):
            asset_path = Path(app.static_folder) / filename
            try:
                details = asset_path.stat()
                version = f"{details.st_mtime_ns:x}-{details.st_size:x}"
            except OSError:
                version = "missing"
            return url_for("static", filename=filename, v=version)

        from .version import VERSION

        return {"static_asset": static_asset, "webmanager_version": VERSION}

    @app.context_processor
    def page_footer():
        """The footer on every page: Feedback, Docs, a contact address
        (System → Settings → Email; else the address email comes from), the
        version (linking to the project on GitHub) and the copyright notice
        from LICENSE."""
        from .version import VERSION

        contact = ""
        try:
            database = db.get_db()
            contact = (db.get_setting(database, "contact_email") or db.get_setting(database, "smtp_from") or "")
        except Exception:  # noqa: BLE001 - never break a page over the footer
            contact = ""
        return {"footer": {"version": VERSION, "contact": contact, "copyright": license_notice(),
                           "project_url": PROJECT_URL}}

    @app.get("/license")
    def license_page():
        """The license, readable by anyone at /license."""
        from flask import render_template

        return render_template("license.html", title="License", text=license_text())

    @app.context_processor
    def replication_role():
        manager = app.extensions.get("replication_manager")
        return {"is_replica": bool(manager and manager.is_replica)}

    @app.context_processor
    def failover_warning():
        from flask import g

        from . import failover

        # Server alerts are for super admins: they are the ones who can act.
        user = getattr(g, "user", None)
        if user is None or not user["is_admin"]:
            return {"failover": None}
        try:
            return {"failover": failover.state(app)}
        except Exception:  # never break a page over the warning
            app.logger.exception("Could not work out the failover state")
            return {"failover": None}

    with app.app_context():
        db.init_db()

    runtime = RuntimeManager(app)
    app.extensions["runtime_manager"] = runtime
    runtime.migrate_site_configs()
    refresh_manager = RepositoryRefreshManager(app)
    app.extensions["repository_refresh_manager"] = refresh_manager

    peer_urls = [url.strip().rstrip("/") for url in app.config["MESH_PEERS"].split(",") if url.strip()]
    invalid_peer_urls = [url for url in peer_urls if not url.startswith(("http://", "https://"))]
    if invalid_peer_urls:
        peer_urls = [url for url in peer_urls if url not in invalid_peer_urls]
        app.logger.warning(
            "Ignoring invalid entries in WEBMANAGER_PEERS (must start with http:// "
            "or https://): %s",
            ", ".join(invalid_peer_urls),
        )
    replica_of = app.config["REPLICA_OF"]
    if replica_of and replica_of not in peer_urls:
        # A replica always keeps an eye on its primary.
        peer_urls.append(replica_of)
    promoted_from = app.config.get("PROMOTED_FROM")
    if promoted_from and promoted_from not in peer_urls:
        # A replica that took over keeps watching the server it replaced, so
        # it notices (and warns) if that one comes back as a second primary.
        peer_urls.append(promoted_from)
    if peer_urls:
        from urllib.parse import urlsplit

        if replica_of:
            # A replica's database is a copy of the primary's, so the dashboard
            # address stored in it is the primary's; use this server's own.
            self_host = (urlsplit(app.config["GOOGLE_REDIRECT_URI"]).hostname or "").lower()
        else:
            try:
                with app.app_context():
                    self_host = domains.dashboard_hostname()
            except Exception:  # pragma: no cover - DB not ready yet is not fatal here
                self_host = ""
        if self_host:
            # Don't poll ourselves when the same list is pasted on every server.
            peer_urls = [
                url for url in peer_urls
                if url == replica_of or urlsplit(url).hostname != self_host
            ]
    app.extensions["notifier"] = notifications.Notifier(app)
    app.extensions["backup_scheduler"] = backups.BackupScheduler(app)
    app.extensions["watchdog"] = watchdog.Watchdog(app)
    app.extensions["status_feed"] = status_api.StatusFeed(app)
    app.extensions["cloudflare_worker"] = cloudflare.Worker(app)
    from . import mailserver

    app.extensions["mail_worker"] = mailserver.Worker(app)
    mesh_hub = mesh.MeshHub(app, peer_urls, app.config["MESH_TOKEN"])
    for saved_url in mesh.load_saved_peers(app):
        # Servers added on the System page or that registered themselves.
        if saved_url not in mesh_hub.urls:
            mesh_hub.urls.append(saved_url)
        mesh_hub.saved_urls.add(saved_url)
        if saved_url not in peer_urls:
            peer_urls.append(saved_url)
    app.extensions["mesh_hub"] = mesh_hub

    # Background work (starting sites, polling peers, scheduled Git checks)
    # runs only in the server itself: run.py asks for it. Anything else that
    # builds the app (`run.py doctor`, a one-off script, the tests) must not
    # start, stop or re-route sites behind the running server's back.
    background = bool(app.config.get("BACKGROUND_TASKS")) and not app.config.get("TESTING")
    if background and managed_files.owned_by_someone_else(app.instance_path):
        # As root, everything it wrote (Nginx configs above all) would end up
        # root-owned, and the server couldn't change it any more.
        app.logger.warning(
            "Not starting WebManager's background work: this process runs as root but "
            "%s belongs to another user. Run it as that user (runuser -u webmanager -- ...).",
            app.instance_path,
        )
        background = False
    if background:
        if replication_manager.is_replica:
            # A replica mirrors config and data on their own schedules; it
            # doesn't start apps or run scheduled Git checks itself (see
            # webmanager/replication.py and data_replication.py).
            app.logger.info(
                "This server is a replica of %s. It will forward writes "
                "there and mirror its database and site/app data.",
                replication_manager.primary_url,
            )
            replication_manager.start()
            data_replication_manager.start()
            config_sync_manager.start()
            runtime.restore_gateway()
        else:
            runtime.restore_sites()
            runtime.restore_gateway()
            if app.config["AUTO_REFRESH_ENABLED"]:
                refresh_manager.start()
        if peer_urls:
            if not app.config["MESH_TOKEN"]:
                app.logger.warning(
                    "WEBMANAGER_PEERS is set without WEBMANAGER_PEER_TOKEN - "
                    "/mesh/status is public and unauthenticated. Set "
                    "WEBMANAGER_PEER_TOKEN to restrict it to your own servers."
                )
        mesh_hub.start()  # also lets servers added later be polled straight away
        if app.config["BACKUPS_ENABLED"]:
            app.extensions["backup_scheduler"].start()
        if app.config["WATCHDOG_ENABLED"]:
            app.extensions["watchdog"].start()
        # Routes domains through Cloudflare when that's set up (it checks
        # each round, and does nothing on a replica).
        app.extensions["cloudflare_worker"].start()
        # Delivers what the built-in mail server queued (does nothing otherwise).
        app.extensions["mail_worker"].start()
        # Analytics reads from running totals kept by this thread.
        from .analytics import keep_index_fresh

        keep_index_fresh(app, Path(app.config["NGINX_ROOT"]) / "access.log")
        if not replication_manager.is_replica:
            # After a restore on a new machine (or a lost disk) the checkouts
            # are gone; clone them again without holding startup up.
            import threading

            threading.Thread(
                target=backups.reclone_missing_sources, args=(app,),
                name="webmanager-reclone", daemon=True,
            ).start()
        from urllib.parse import urlsplit

        plain_http = [
            url
            for url in dict.fromkeys([*peer_urls, replica_of])
            if url.startswith("http://")
            and (urlsplit(url).hostname or "") not in {"localhost", "127.0.0.1", "::1"}
        ]
        if plain_http:
            app.logger.warning(
                "%s use plain http://, so the peer token (and, for a replica, "
                "session and database data) crosses the network unencrypted. "
                "Fine on a private network; otherwise use https:// or a VPN.",
                ", ".join(plain_http),
            )

    @app.errorhandler(404)
    def not_found(_error):
        return render_template(
            "error.html",
            title="Page not found",
            message="The page may have moved, or you may not have access to it.",
            error_code=404,
        ), 404

    @app.errorhandler(400)
    def bad_request(error):
        return render_template(
            "error.html",
            title="Invalid request",
            message=getattr(error, "description", "The request could not be processed."),
            error_code=400,
        ), 400

    @app.errorhandler(403)
    def forbidden(_error):
        return render_template(
            "error.html",
            title="Access denied",
            message="You do not have permission to open that page.",
            error_code=403,
        ), 403

    @app.errorhandler(401)
    def unauthorized(_error):
        return render_template(
            "error.html",
            title="Please sign in",
            message="Your session has ended or you are not signed in.",
            error_code=401,
        ), 401

    @app.errorhandler(405)
    def method_not_allowed(_error):
        return render_template(
            "error.html",
            title="That action isn't available here",
            message="The page was opened in a way it doesn't support. Go back and try again from the dashboard.",
            error_code=405,
        ), 405

    @app.errorhandler(500)
    def server_error(_error):
        return render_template(
            "error.html",
            title="Something went wrong",
            message="WebManager hit an unexpected error. It has been logged; try again in a moment.",
            error_code=500,
        ), 500

    @app.errorhandler(413)
    def too_large(_error):
        return render_template(
            "error.html",
            title="Request too large",
            message="The submitted request was larger than the allowed limit.",
            error_code=413,
        ), 413

    @app.get("/healthz")
    def health():
        """Liveness for monitors.

        Plain /healthz answers exactly {"status": "ok"}: the updater already
        installed on every server compares the whole answer before it
        installs a new version, so anything more here makes every update
        fail. Asking with ?role= adds this server's role: ?role=primary
        answers 503 unless this server is the primary (for a load balancer
        in front of a primary and its replicas), ?role=any never filters."""
        db.get_db().execute("SELECT 1").fetchone()
        if "role" not in request.args:
            return {"status": "ok"}
        role = replication.server_role(app)
        wanted = request.args.get("role", "").strip().lower()
        if wanted not in ("", "any") and wanted != role["role"]:
            return {"status": "wrong-role", **role}, 503
        return {"status": "ok", **role}

    @app.after_request
    def security_headers(response):
        if request.method == "POST" and response.status_code in {301, 302}:
            response.status_code = 303
        if request.endpoint == "static":
            if request.args.get("v"):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "no-cache"
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
        )
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        # Everything the pages use is served from here (no inline scripts or
        # styles, no third-party assets), so nothing else is allowed to run.
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'self'; "
            "frame-ancestors 'none'; form-action 'self'",
        )
        if app.config["SESSION_COOKIE_SECURE"]:
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000"
            )
        if request.endpoint != "static" and "Cache-Control" not in response.headers:
            # Pages contain CSRF tokens and account data; keep them out of
            # shared and back/forward caches.
            response.headers["Cache-Control"] = "no-store"
        return response

    return app
