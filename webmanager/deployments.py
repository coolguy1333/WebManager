import re
import shutil
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit

from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.datastructures import MultiDict

from .access_control import (
    RESOURCE_MANAGE_ALL,
    RESOURCE_VIEW_ALL,
    can_manage_site,
    can_manage_resource,
    can_view_site,
    can_view_resource,
    has_permission,
    site_access_levels,
    can_delete_site,
)
from . import accounts, app_limits, cloudflare, github, mailer, mcp_oauth, notifications, own_domains, sharing
from .watchdog import uptime_summary
from .analytics import aggregate_analytics
from .db import get_db
from .domains import (
    available_domains,
    domain_usable_by,
    dashboard_hostname,
    binding_hostname,
    blocked_domain_names,
    domain_root_owner,
    hostname_owner,
    domain_is_dashboard,
    default_domain,
    domain_is_blocked,
    site_domain_bindings,
    site_hostname,
    site_hostnames,
)
from .git_service import (
    GitError,
    check_repository_host,
    clone_repository,
    create_deploy_key,
    display_repo_url,
    normalize_repo_url,
    test_repository_access,
    find_index_folders,
    is_ssh_url,
    SSH_ADMIN_ONLY,
    repo_name_from_url,
    repository_commit,
    resolve_folder,
    validate_repo_url,
)
from .nginx import NginxConfigError, build_app_config, build_site_config, validate_site_config
from .repository_refresh import (
    DEFAULT_CHECK_MINUTES,
    INTERVAL_UNITS,
    MAX_REFRESH_MINUTES,
    MIN_REFRESH_MINUTES,
    format_interval,
    next_refresh_time,
    split_interval,
)
from . import apps as app_support
from . import quotas, source_address
from .security import login_required, safe_local_path, validate_csrf
from .services import RuntimeErrorDetail, allocate_port, port_is_available


bp = Blueprint("deployments", __name__)
bp.add_app_template_filter(format_interval, "interval")
bp.add_app_template_global(split_interval, "split_interval")
SLUG_RE = re.compile(r"[^a-z0-9]+")
HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
# Two people asked for the same address or port at the same moment and the
# database kept only the first; say that instead of the database's own words.
JUST_TAKEN = "that address was taken a moment ago. Try again."


CONTROL_CHARACTERS_RE = re.compile(r"[\x00-\x1f\x7f]")


# Folder names that describe build output rather than the site itself.
BUILD_FOLDERS = {"dist", "build", "out", "_site", "public", "www", "site", "html"}
GENERIC_FOLDERS = BUILD_FOLDERS | {"src", "static", "web", "app", "client", "frontend"}


def _title_from(value: str) -> str:
    return value.replace("_", " ").replace("-", " ").replace(".", " ").strip().title() or "Site"


def valid_site_name(name: str) -> bool:
    return bool(name) and len(name) <= 80 and not CONTROL_CHARACTERS_RE.search(name)


APP_HOST_PERMISSION = "apps.host"


def can_host_apps() -> bool:
    """Apps are opt-in per server and per person."""
    return bool(current_app.config.get("APPS_ENABLED")) and (
        bool(g.user and g.user["is_admin"]) or has_permission(APP_HOST_PERMISSION)
    )


def app_manifest(site):
    try:
        return app_support.load_manifest(
            Path(site["document_root"]), current_app.config["APP_DEFAULT_MEMORY_MB"]
        ), None
    except app_support.AppError as exc:
        return None, str(exc)


def slugify(value: str) -> str:
    # Cut first, then strip: cutting a long name can leave a dash at the end,
    # and a hostname label may not end in one.
    return SLUG_RE.sub("-", value.lower()).strip("-")[:48].strip("-") or "site"


def unique_slug(database, value: str, exclude_site_id: int | None = None) -> str:
    base = slugify(value)
    slug = base
    suffix = 2
    while database.execute(
        "SELECT 1 FROM sites WHERE slug = ? AND id != ?",
        (slug, exclude_site_id or -1),
    ).fetchone():
        suffix_text = f"-{suffix}"
        slug = f"{base[:48 - len(suffix_text)].rstrip('-')}{suffix_text}"
        suffix += 1
    return slug


def request_hostname() -> str:
    hostname = urlsplit(request.host_url).hostname or "localhost"
    return f"[{hostname}]" if ":" in hostname else hostname


def action_redirect(endpoint: str, **values):
    requested = safe_local_path(request.form.get("next", "").strip())
    if requested:
        return redirect(requested, code=303)
    return redirect(url_for(endpoint, **values), code=303)


def site_public_url(site) -> str:
    hostname = site_hostname(get_db(), site)
    if hostname:
        scheme = current_app.config["SITE_PUBLIC_SCHEME"]
        return f"{scheme}://{hostname}"
    return f"http://{request_hostname()}:{site['port']}"


def site_public_urls(site) -> list[str]:
    hostnames = site_hostnames(get_db(), site)
    if hostnames:
        scheme = current_app.config["SITE_PUBLIC_SCHEME"]
        return [f"{scheme}://{hostname}" for hostname in hostnames]
    return [f"http://{request_hostname()}:{site['port']}"]


def site_routing_details(site) -> list[dict[str, str]]:
    database = get_db()
    details = []
    for binding in site_domain_bindings(database, site):
        hostname = binding_hostname(site, binding)
        details.append(
            {
                "hostname": hostname,
                "use_domain_root": binding["use_domain_root"],
                "is_primary": binding["is_primary"],
                "origin": "http://localhost:8080",
                "local_test": (
                    f"curl -I -H 'Host: {hostname}' http://127.0.0.1:8080/"
                ),
            }
        )
    return details


def site_domain_summary(site):
    bindings = site_domain_bindings(get_db(), site)
    groups = {"root": [], "subdomains": [], "aliases": []}
    items = []
    main = None
    for binding in bindings:
        hostname = binding_hostname(site, binding)
        item = {
            **binding,
            "hostname": hostname,
            "url": f"{current_app.config['SITE_PUBLIC_SCHEME']}://{hostname}",
            "label": (
                "Root domain"
                if binding["use_domain_root"]
                else "Primary subdomain"
                if binding["is_primary"]
                else "Custom subdomain"
                if binding["hostname_prefix"]
                else "Alias"
            ),
        }
        items.append(item)
        if binding["is_primary"]:
            main = item
        if binding["use_domain_root"]:
            groups["root"].append(item)
        elif not binding["is_primary"] and not binding["hostname_prefix"]:
            groups["aliases"].append(item)
        else:
            groups["subdomains"].append(item)
    return {
        "main": main,
        "items": items,
        "groups": groups,
        "count": len(bindings),
    }


def repository_update_display(repository):
    keys = repository.keys()
    state_key = (
        "update_state"
        if "update_state" in keys
        else "repository_update_state"
    )
    interval_key = (
        "auto_refresh_minutes"
        if "auto_refresh_minutes" in keys
        else "repository_auto_refresh_minutes"
    )
    error_key = (
        "update_error"
        if "update_error" in keys
        else "repository_update_error"
    )
    fallback_error_key = "error" if "error" in keys else "repository_error"
    mode_key = "update_mode" if "update_mode" in keys else "repository_update_mode"
    pending_key = "pending_commit" if "pending_commit" in keys else "repository_pending_commit"
    state = repository[state_key] or "idle"
    automatic = repository[mode_key] == "auto" if mode_key in keys else False
    interval = repository[interval_key]
    if state == "checking":
        label = "Checking"
    elif state == "updating":
        label = "Updating"
    elif state == "failed":
        label = "Failed"
    elif pending_key in keys and repository[pending_key]:
        label = "Update ready"
    elif automatic:
        label = f"Auto every {format_interval(interval)}"
    else:
        label = "Notify only"
    return {
        "state": state,
        "label": label,
        "automatic": automatic,
        "enabled": automatic,
        "interval": interval,
        "error": repository[error_key] or repository[fallback_error_key],
    }


def site_attention_reasons(site, pending_update=True):
    """Why this site needs someone's attention. ``pending_update`` False leaves
    out "a source update is waiting for approval": for someone who can't
    approve it, and where the page already asks for the approval."""
    reasons = []
    is_app = "kind" in site.keys() and site["kind"] == "app"
    if is_app and site["last_error"] and site["status"] in ("error", "running"):
        # App errors carry container logs after the first line; the logs are
        # shown in full on the app page.
        summary = site["last_error"].strip().splitlines()[0]
        if site["status"] == "running":
            summary += " The previous version is still running."
        reasons.append(summary)
    elif site["status"] == "error":
        reasons.append(site["last_error"] or "The hosting process failed.")
    elif site["status"] == "running" and not site["runtime_backend"] and not (
        "kind" in site.keys() and site["kind"] == "app"
    ):
        reasons.append("The site is marked running but has no active hosting backend.")
    document_root = Path(site["document_root"])
    if not document_root.is_dir():
        reasons.append("The selected repository folder is missing.")
    elif is_app:
        if not (document_root / app_support.DOCKERFILE_NAME).is_file():
            reasons.append("The app's Dockerfile is missing.")
    elif not (document_root / site["index_file"]).is_file():
        reasons.append(f"The required index page {site['index_file']} is missing.")
    if (
        "repository_update_state" in site.keys()
        and site["repository_update_state"] == "failed"
    ):
        prefix = (
            "Automatic update failed"
            if site["repository_update_mode"] == "auto"
            else "Source update check failed"
        )
        reasons.append(
            f"{prefix}: "
            f"{site['repository_update_error'] or site['repository_error'] or 'unknown error'}"
        )
    if pending_update and "repository_pending_commit" in site.keys() and site["repository_pending_commit"]:
        reasons.append(
            f"A source update ({site['repository_pending_commit'][:7]}) is ready "
            "and waiting for approval."
        )
    return list(dict.fromkeys(reasons))


SITE_LOG_TAIL_BYTES = 128 * 1024


def recent_site_log(site_id: int, limit=80):
    """The last lines of a site's log. Only the end of the file is read: an
    app's build log keeps growing with every rebuild."""
    path = Path(current_app.config["LOG_ROOT"]) / f"site-{site_id}.log"
    try:
        with path.open("rb") as handle:
            size = handle.seek(0, 2)
            handle.seek(max(0, size - SITE_LOG_TAIL_BYTES))
            data = handle.read()
    except OSError:
        return ""
    lines = data.decode("utf-8", errors="replace").splitlines()
    if size > SITE_LOG_TAIL_BYTES:
        lines = lines[1:]  # the first line was cut in half
    return "\n".join(lines[-limit:])


def requested_additional_domains(database, primary_domain_id: int | None, form=None):
    form = request.form if form is None else form
    requested_ids = {
        int(value)
        for value in form.getlist("additional_domain_ids")
        if value.isdigit()
    }
    if primary_domain_id:
        requested_ids.discard(primary_domain_id)
    if not requested_ids:
        return []
    placeholders = ",".join("?" for _ in requested_ids)
    rows = database.execute(
        f"SELECT * FROM domains WHERE id IN ({placeholders}) ORDER BY name COLLATE NOCASE",
        tuple(sorted(requested_ids)),
    ).fetchall()
    if len(rows) != len(requested_ids):
        abort(400, "Unknown additional domain.")
    return rows


def requested_alias_bindings(
    database,
    primary_domain_id: int | None,
    site_slug: str,
    legacy_use_domain_root=False,
):
    if "alias_configuration" not in request.form:
        return [
            {
                "domain": domain,
                "use_domain_root": legacy_use_domain_root,
                "hostname_prefix": None,
            }
            for domain in requested_additional_domains(database, primary_domain_id)
        ]

    bindings = []
    domains = database.execute(
        "SELECT * FROM domains ORDER BY name COLLATE NOCASE"
    ).fetchall()
    for domain in domains:
        if domain["id"] == primary_domain_id:
            continue
        if request.form.get(f"alias_enabled_{domain['id']}") != "on":
            continue
        mode = request.form.get(f"alias_mode_{domain['id']}", "alternate")
        if mode not in {"alternate", "subdomain", "root"}:
            abort(400, "Unknown alias hosting mode.")
        prefix = None
        if mode == "subdomain":
            prefix = request.form.get(f"alias_prefix_{domain['id']}", "").strip().lower()
            if not HOST_LABEL_RE.fullmatch(prefix):
                raise ValueError(
                    f"Enter a valid subdomain for {domain['name']}."
                )
        bindings.append(
            {
                "domain": domain,
                "use_domain_root": mode == "root",
                "hostname_prefix": prefix if prefix != site_slug else None,
            }
        )
    return bindings


def validate_site_domains(
    database,
    domains,
    use_domain_root,
    exclude_site_id=None,
    allowed_blocked_domain_ids=(),
):
    blocked = blocked_domain_names(database)
    allowed_blocked_domain_ids = set(allowed_blocked_domain_ids)
    for domain in domains:
        if domain["id"] not in allowed_blocked_domain_ids and not domain_usable_by(domain, g.user):
            raise ValueError("Unknown domain.")
        if (
            domain_is_blocked(domain["name"], blocked)
            and domain["id"] not in allowed_blocked_domain_ids
        ):
            raise ValueError(f"{domain['name']} is blocked by an administrator.")
        hostname = domain["name"] if use_domain_root else None
        if hostname and domain_is_dashboard(database, hostname):
            raise ValueError(
                "The WebManager dashboard hostname cannot also host a site."
            )
        if use_domain_root:
            owner = domain_root_owner(database, domain["id"], exclude_site_id)
            if owner:
                raise ValueError(
                    f"{domain['name']} already has a site at its root."
                )


def validate_site_bindings(
    database,
    bindings,
    site_slug,
    exclude_site_id=None,
    allowed_blocked_domain_ids=(),
):
    blocked = blocked_domain_names(database)
    allowed_blocked_domain_ids = set(allowed_blocked_domain_ids)
    hostnames = set()
    site_stub = {"slug": site_slug}
    for binding in bindings:
        domain = binding["domain"]
        if domain["id"] not in allowed_blocked_domain_ids and not domain_usable_by(domain, g.user):
            raise ValueError("Unknown domain.")
        if (
            domain_is_blocked(domain["name"], blocked)
            and domain["id"] not in allowed_blocked_domain_ids
        ):
            raise ValueError(f"{domain['name']} is blocked by an administrator.")
        normalized = {
            "domain": domain["name"],
            "use_domain_root": binding["use_domain_root"],
            "hostname_prefix": binding.get("hostname_prefix"),
        }
        hostname = binding_hostname(site_stub, normalized)
        if hostname in hostnames:
            raise ValueError(f"{hostname} is selected more than once.")
        hostnames.add(hostname)
        if domain_is_dashboard(database, hostname):
            raise ValueError(
                "The WebManager dashboard hostname cannot also host a site."
            )
        if binding["use_domain_root"]:
            owner = domain_root_owner(database, domain["id"], exclude_site_id)
            if owner:
                raise ValueError(
                    f"{domain['name']} already has a site at its root."
                )
        owner = hostname_owner(database, hostname, exclude_site_id)
        if owner:
            raise ValueError(
                f"{hostname} is already used by {owner['name']}."
            )


def refresh_routing():
    """Rewrite Nginx configs and reload so addresses match the database."""
    runtime = current_app.extensions["runtime_manager"]
    try:
        if runtime.nginx_binary:
            runtime.apply_nginx_configs()
        else:
            runtime.sync_nginx_configs()
    except RuntimeErrorDetail as exc:
        current_app.logger.warning("Could not refresh Nginx routing: %s", exc)


def repository_path_is_managed(path: str | Path) -> bool:
    root = Path(current_app.config["REPOSITORY_ROOT"]).resolve()
    candidate = Path(path).resolve()
    return candidate != root and root in candidate.parents


def owned_repository(repository_id: int, manage=False):
    repository = get_db().execute(
        "SELECT * FROM repositories WHERE id = ?",
        (repository_id,),
    ).fetchone()
    allowed = (
        can_manage_resource(repository["user_id"])
        if repository is not None and manage
        else repository is not None and can_view_resource(repository["user_id"])
    )
    if not allowed:
        abort(404)
    return repository


def owned_site(site_id: int, manage=False):
    database = get_db()
    site = database.execute(
        """
        SELECT sites.*, repositories.name AS repository_name,
               repositories.url AS repository_url,
               repositories.pending_commit AS repository_pending_commit,
               repositories.pending_at AS repository_pending_at,
               repositories.update_mode AS repository_update_mode,
               repositories.auto_refresh_minutes AS repository_auto_refresh_minutes,
               repositories.last_checked_at AS repository_last_checked_at,
               repositories.last_update_at AS repository_last_update_at,
               repositories.update_state AS repository_update_state,
               repositories.update_error AS repository_update_error,
               repositories.error AS repository_error,
               domains.name AS domain_name
        FROM sites
        JOIN repositories ON repositories.id = sites.repository_id
        LEFT JOIN domains ON domains.id = sites.domain_id
        WHERE sites.id = ?
        """,
        (site_id,),
    ).fetchone()
    allowed = site is not None and (
        can_manage_site(site, database) if manage else can_view_site(site, database)
    )
    if not allowed:
        abort(404)
    return site


@bp.get("/")
@login_required
def dashboard():
    database = get_db()
    active_view = request.args.get("view", "sites")
    if active_view not in {"sites", "apps", "sources"}:
        active_view = "sites"
    if active_view == "apps" and not current_app.config.get("APPS_ENABLED"):
        active_view = "sites"
    show_all = has_permission(RESOURCE_VIEW_ALL) or has_permission(RESOURCE_MANAGE_ALL)
    sites = database.execute(
        """
        SELECT sites.*, repositories.name AS repository_name,
               repositories.error AS repository_error,
               repositories.update_state AS repository_update_state,
               repositories.update_error AS repository_update_error,
               repositories.auto_refresh_minutes AS repository_auto_refresh_minutes,
               repositories.update_mode AS repository_update_mode,
               repositories.pending_commit AS repository_pending_commit,
               users.display_name AS owner_name, users.email AS owner_email,
               pools.name AS pool_name, domains.name AS domain_name
        FROM sites JOIN repositories ON repositories.id = sites.repository_id
        JOIN users ON users.id = sites.user_id
        LEFT JOIN domains ON domains.id = sites.domain_id
        LEFT JOIN pool_sites ON pool_sites.site_id = sites.id
        LEFT JOIN pools ON pools.id = pool_sites.pool_id
        ORDER BY sites.created_at DESC
        """
    ).fetchall()
    access_levels = site_access_levels(database, g.user["id"])
    if not show_all:
        sites = [
            site
            for site in sites
            if site["user_id"] == g.user["id"] or site["id"] in access_levels
        ]
    if active_view == "apps":
        sites = [site for site in sites if site["kind"] == "app"]
    elif active_view == "sites":
        sites = [site for site in sites if site["kind"] != "app"]
    manageable_site_ids = {
        site["id"]
        for site in sites
        if site["user_id"] == g.user["id"]
        or has_permission(RESOURCE_MANAGE_ALL)
        or access_levels.get(site["id"], 0) >= 2
    }
    site_domain_summaries = {
        site["id"]: site_domain_summary(site)
        for site in sites
    }
    attention_reasons = {
        site["id"]: site_attention_reasons(site, pending_update=can_manage_resource(site["user_id"]))
        for site in sites
    }
    repository_where = "" if show_all else "WHERE repositories.user_id = ?"
    parameters = () if show_all else (g.user["id"],)
    repositories = database.execute(
        f"""
        SELECT repositories.*, COUNT(sites.id) AS site_count,
               GROUP_CONCAT(sites.name, ', ') AS affected_site_names,
               users.display_name AS owner_name, users.email AS owner_email
        FROM repositories LEFT JOIN sites ON sites.repository_id = repositories.id
        JOIN users ON users.id = repositories.user_id
        {repository_where}
        GROUP BY repositories.id
        ORDER BY repositories.created_at DESC
        """,
        parameters,
    ).fetchall()
    summary = {
        "running": sum(site["status"] == "running" for site in sites),
        "stopped": sum(site["status"] == "stopped" for site in sites),
        "attention": sum(bool(attention_reasons[site["id"]]) for site in sites),
        "repositories": len(repositories),
    }
    # The filter above the list counts rows the way the list shows them: a row
    # that needs attention is listed there only, whatever its status.
    shown_as = [
        "attention" if attention_reasons[site["id"]] else ("running" if site["status"] == "running" else "stopped")
        for site in sites
    ]
    summary["filter"] = {status: shown_as.count(status) for status in ("running", "stopped", "attention")}
    repository_update_states = {
        repository["id"]: repository_update_display(repository)
        for repository in repositories
    }
    # Which sites and apps each source feeds (named in the list and in the
    # warning before it is removed).
    repository_sites = {repository["id"]: [] for repository in repositories}
    if active_view == "sources" and repositories:
        for row in database.execute(
            f"""
            SELECT id, name, kind, status, repository_id FROM sites
            WHERE repository_id IN ({",".join("?" for _ in repositories)})
            ORDER BY name COLLATE NOCASE
            """,
            tuple(repository["id"] for repository in repositories),
        ).fetchall():
            repository_sites[row["repository_id"]].append(row)
    return render_template(
        "dashboard.html",
        repository_sites=repository_sites,
        deploy_key=deploy_public_key() if active_view == "sources" and g.user["is_admin"] else None,
        ssh_sources_to_check=_ssh_sources_to_check(database) if active_view == "sources" and g.user["is_admin"] else [],
        github=github.connection(database, g.user["id"]) if active_view == "sources" else None,
        github_ready=active_view == "sources" and github.connect_ready(database),
        title={"sites": "Sites", "apps": "Apps"}.get(active_view, "Sources"),
        sites=sites,
        repositories=repositories,
        port_min=current_app.config["SITE_PORT_MIN"],
        port_max=current_app.config["SITE_PORT_MAX"],
        summary=summary,
        host=request_hostname(),
        site_public_url=site_public_url,
        site_public_urls=site_public_urls,
        site_domains=available_domains(database),
        refresh_min=MIN_REFRESH_MINUTES,
        refresh_max=MAX_REFRESH_MINUTES,
        show_all=show_all,
        manage_all=has_permission(RESOURCE_MANAGE_ALL),
        manageable_site_ids=manageable_site_ids,
        site_domain_summaries=site_domain_summaries,
        attention_reasons=attention_reasons,
        repository_update_states=repository_update_states,
        auto_refresh_service_enabled=current_app.config["AUTO_REFRESH_ENABLED"],
        active_view=active_view,
        quota=quotas.summary(database, g.user["id"]),
        apps_enabled=bool(current_app.config.get("APPS_ENABLED")),
        can_host_apps=can_host_apps(),
        container_stats=(
            current_app.extensions["runtime_manager"].stats_for_sites(
                [site["id"] for site in sites]
            )
            if active_view == "apps"
            else {}
        ),
    )


ANALYTICS_PERIODS = (7, 30, 90)
REFRESH_COOLDOWN_SECONDS = 15


def visible_sites(database):
    """Sites the signed-in user may view (all of them for view-all roles)."""
    show_all = has_permission(RESOURCE_VIEW_ALL) or has_permission(RESOURCE_MANAGE_ALL)
    sites = database.execute(
        """
        SELECT sites.*, repositories.name AS repository_name,
               users.display_name AS owner_name, users.email AS owner_email,
               pools.name AS pool_name, domains.name AS domain_name
        FROM sites JOIN repositories ON repositories.id = sites.repository_id
        JOIN users ON users.id = sites.user_id
        LEFT JOIN domains ON domains.id = sites.domain_id
        LEFT JOIN pool_sites ON pool_sites.site_id = sites.id
        LEFT JOIN pools ON pools.id = pool_sites.pool_id
        ORDER BY sites.name COLLATE NOCASE
        """
    ).fetchall()
    if show_all:
        return sites, True
    access_levels = site_access_levels(database, g.user["id"])
    return [
        site
        for site in sites
        if site["user_id"] == g.user["id"] or site["id"] in access_levels
    ], False


@bp.get("/analytics")
@login_required
def analytics():
    database = get_db()
    sites, show_all = visible_sites(database)
    try:
        days = int(request.args.get("days", 30))
    except ValueError:
        days = 30
    if days not in ANALYTICS_PERIODS:
        days = 30
    requested_site = request.args.get("site", "all")
    selected = next(
        (site for site in sites if str(site["id"]) == requested_site),
        None,
    )
    hostnames = {site["id"]: site_hostnames(database, site) for site in sites}
    scope = {selected["id"]: hostnames[selected["id"]]} if selected else hostnames
    data = aggregate_analytics(
        Path(current_app.config["NGINX_ROOT"]) / "access.log",
        scope,
        days,
    )
    ranked = sorted(
        (site for site in sites if site["id"] in scope),
        key=lambda site: data["per_site"][site["id"]]["requests"],
        reverse=True,
    )
    return render_template(
        "analytics.html",
        title="Analytics",
        data=data,
        sites=sites,
        ranked_sites=ranked,
        selected_site=selected,
        hostnames=hostnames,
        days=days,
        periods=ANALYTICS_PERIODS,
        show_all=show_all,
    )


@bp.post("/repositories/inspect")
@login_required
def inspect_repository():
    validate_csrf()
    database = get_db()
    raw_url, branch_in_url = normalize_repo_url(request.form.get("repository_url", ""))
    branch = request.form.get("branch", "").strip() or branch_in_url

    try:
        if branch and len(branch) > 200:
            raise GitError("Branch name must be 200 characters or fewer.")
        url = validate_repo_url(raw_url)
        _refuse_ssh(database, url)
        git_options = None if g.user["is_admin"] else check_repository_host(url, _lan_git_hosts())
    except GitError as exc:
        flash(str(exc), "error")
        return redirect(url_for("deployments.new_site"), code=303)

    limit_error = quotas.check(database, g.user["id"], "sources")
    if limit_error:
        flash(limit_error, "error")
        return redirect(url_for("deployments.new_site"), code=303)

    name = repo_name_from_url(url)
    cursor = database.execute(
        """
        INSERT INTO repositories (
            user_id, name, url, branch, local_path, status,
            auto_refresh_minutes, next_refresh_at, update_mode
        )
        VALUES (?, ?, ?, ?, '', 'cloning', ?, ?, 'approval')
        """,
        (
            g.user["id"], name, display_repo_url(url), branch,
            DEFAULT_CHECK_MINUTES, next_refresh_time(DEFAULT_CHECK_MINUTES),
        ),
    )
    limit_error = quotas.over_limit(database, g.user["id"], "sources")
    if limit_error:
        database.rollback()
        flash(limit_error, "error")
        return redirect(url_for("deployments.new_site"), code=303)
    repository_id = cursor.lastrowid
    target = Path(current_app.config["REPOSITORY_ROOT"]) / str(g.user["id"]) / str(repository_id)
    database.execute(
        "UPDATE repositories SET local_path = ? WHERE id = ?",
        (str(target.resolve()), repository_id),
    )
    database.commit()

    try:
        clone_repository(
            url, target, branch,
            max_bytes=current_app.config.get("MAX_REPOSITORY_BYTES") or None,
            git_env=github.git_env_for(database, g.user["id"], url),
            git_options=git_options,
        )
        current_commit = repository_commit(target)
        candidates = find_index_folders(target)
        database.execute(
            """
            UPDATE repositories
            SET status = 'ready', error = NULL,
                update_state = 'idle', update_error = NULL,
                last_checked_at = CURRENT_TIMESTAMP,
                current_commit = ?,
                last_refreshed_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (current_commit, repository_id),
        )
        database.commit()
    except GitError as exc:
        # Don't leave a broken source behind (it would also use up one of the
        # person's source slots); just explain what went wrong.
        database.execute("DELETE FROM repositories WHERE id = ?", (repository_id,))
        database.commit()
        if repository_path_is_managed(target):
            shutil.rmtree(target, ignore_errors=True)
        flash(f"Could not clone {display_repo_url(url)}: {exc}{_private_hint(database, url)}",
              "error")
        return redirect(url_for("deployments.new_site"), code=303)

    if not candidates and not app_support.find_app_folders(target):
        flash(
            "Repository cloned, but it has no index.html (for a site) and no Dockerfile with "
            "webmanager.json (for an app), so there is nothing to deploy yet.",
            "warning",
        )
    return redirect(url_for("deployments.select_folder", repository_id=repository_id))


@bp.get("/repositories/<int:repository_id>/select")
@login_required
def select_folder(repository_id):
    repository = owned_repository(repository_id, manage=True)
    candidates, app_candidates, choices, recommended, suggested_name = deploy_options(repository)
    selected_choice = next((choice for choice in choices if not choice["blocked"]), None)
    # After a refused deploy (deploy_choice): show what was typed again.
    draft = session.pop("deploy_draft", None)
    if not isinstance(draft, dict) or draft.get("repository_id") != repository_id:
        draft = None
    if draft:
        picked = next(
            (choice for choice in choices if choice["value"] == draft.get("choice") and not choice["blocked"]),
            None,
        )
        if picked:
            selected_choice = {**picked, "name": draft.get("site_name") or picked["name"],
                               "slug": draft.get("slug") or picked["slug"]}
        else:
            draft = None
    return _select_folder_page(repository, candidates, app_candidates, choices, recommended, suggested_name,
                               selected_choice, draft)


def deploy_options(repository):
    """What a source holds that can be deployed: (site folders, app folders,
    choices best first, index of the recommended site folder, suggested name).
    For the New site page and the Claude connector (mcp.py)."""
    candidates = find_index_folders(Path(repository["local_path"]))
    suggested_name = _title_from(repository["name"])
    for candidate in candidates:
        parts = [] if candidate["folder"] == "." else candidate["folder"].split("/")
        meaningful = [part for part in parts if part.lower() not in GENERIC_FOLDERS]
        candidate["suggested_name"] = (
            _title_from(meaningful[-1]) if meaningful else suggested_name
        )
        candidate["suggested_slug"] = slugify(candidate["suggested_name"])
        candidate["parent"] = "/".join(parts[:-1])
        candidate["leaf"] = parts[-1] if parts else ""
        candidate["is_build_output"] = bool(parts) and parts[-1].lower() in BUILD_FOLDERS
    recommended = next(
        (index for index, candidate in enumerate(candidates) if candidate["is_build_output"]),
        0,
    )
    app_candidates = app_support.find_app_folders(Path(repository["local_path"]), include_incomplete=True)
    choices = _deploy_choices(repository, candidates, app_candidates, recommended)
    return candidates, app_candidates, choices, recommended, suggested_name


def _select_folder_page(repository, candidates, app_candidates, choices, recommended, suggested_name,
                        selected_choice, draft):
    return render_template(
        "select_folder.html",
        title=f"Deploy {repository['name']}",
        choices=choices,
        selected_choice=selected_choice,
        draft=draft or {},
        app_candidates=app_candidates,
        can_host_apps=can_host_apps(),
        apps_enabled=bool(current_app.config.get("APPS_ENABLED")),
        repository=repository,
        candidates=candidates,
        suggested_name=suggested_name,
        suggested_slug=slugify(suggested_name),
        recommended_index=recommended,
        quota=quotas.summary(get_db(), repository["user_id"]),
        port_min=current_app.config["SITE_PORT_MIN"],
        port_max=current_app.config["SITE_PORT_MAX"],
        site_domains=available_domains(get_db()),
        site_public_scheme=current_app.config["SITE_PUBLIC_SCHEME"],
    )


def _deploy_choices(repository, candidates, app_candidates, recommended_site) -> list[dict]:
    """Everything in a repository that can be deployed, best first: an app
    (a folder with a Dockerfile and webmanager.json) before a website (a
    folder with an index page), the repository root before sub folders, a
    build output folder (dist/, build/...) before its sources. "blocked" says
    why one can't be deployed here (app hosting off, no permission...)."""
    database = get_db()
    domains = available_domains(database)
    repo_name = _title_from(repository["name"])
    # Where to fix it, for a super admin; others just ask one.
    fix = (lambda place: f" Turn it on under System → {place}.") if g.user["is_admin"] else (lambda _place: " Ask an administrator.")
    choices = []
    for app in sorted(app_candidates, key=lambda item: (bool(item["error"]), item["folder"] != ".", item["folder"])):
        parts = [] if app["folder"] == "." else app["folder"].split("/")
        meaningful = [part for part in parts if part.lower() not in GENERIC_FOLDERS]
        name = _title_from(meaningful[-1]) if meaningful else repo_name
        blocked = app["error"]
        if not blocked and not current_app.config.get("APPS_ENABLED"):
            blocked = "App hosting is turned off on this server." + fix("App hosting")
        elif not blocked and not can_host_apps():
            blocked = "Your plan doesn't include apps. Ask an administrator."
        elif not blocked and not domains:
            blocked = "Apps need a public domain, and this server has none yet." + (
                " Add one under System → Domains." if g.user["is_admin"] else " Ask an administrator."
            )
        elif not blocked and not g.user["is_admin"]:
            # Say so before the form is filled in, not after it is sent.
            blocked = quotas.check(database, repository["user_id"], "apps")
        choices.append({
            "value": f"app:{app['folder']}", "kind": "app", "folder": app["folder"],
            "name": name, "slug": slugify(name), "blocked": blocked,
            "needs_manifest": bool(app.get("needs_manifest")), "manifest": app["manifest"],
        })
    sites = list(enumerate(candidates))
    sites.sort(key=lambda pair: (pair[0] != recommended_site, pair[0]))
    for _index, candidate in sites:
        choices.append({
            "value": f"site:{candidate['folder']}", "kind": "site", "folder": candidate["folder"],
            "name": candidate["suggested_name"], "slug": candidate["suggested_slug"], "blocked": None,
            "index_file": candidate["index_file"], "is_build_output": candidate["is_build_output"],
        })
    return choices


@bp.route("/account", methods=("GET", "POST"))
@login_required
def account():
    """Your own account: your plan, what you're using of it, and your name."""
    database = get_db()
    if request.method == "POST":
        validate_csrf()
        name = " ".join((request.form.get("display_name") or "").split())
        from .activity import is_reserved_name

        if len(name) > 100:
            flash("Names can be at most 100 characters.", "error")
        elif is_reserved_name(name):
            flash("That name is reserved for WebManager itself. Choose another.", "error")
        else:
            database.execute("UPDATE users SET display_name = ? WHERE id = ?", (name or None, g.user["id"]))
            database.commit()
            flash("Saved.", "success")
        return redirect(url_for("deployments.account"))
    from .plans import plan_for

    user = database.execute("SELECT * FROM users WHERE id = ?", (g.user["id"],)).fetchone()
    prefs = notifications.user_prefs(user)
    mail_ready = mailer.configured(database)
    owner = app_limits.owner_caps(database, user["id"], current_app.config)
    cloudflare_on = cloudflare.enabled(database)
    own = [
        {**dict(row), "record": own_domains.record(row), "verify_by": own_domains.verify_deadline(row),
         "removal_warning": own_domains.removal_warning(database, row["id"]),
         "sites": own_domains.affected_sites(database, row["id"]),
         "routes": cloudflare.routes_for_domain(database, row["id"]) if cloudflare_on else [],
         # In WebManager's own Cloudflare account: it makes the DNS records itself.
         "same_account": cloudflare.domain_zone(database, row["name"]) if cloudflare_on else None}
        for row in database.execute(
            "SELECT * FROM domains WHERE owner_user_id = ? ORDER BY name COLLATE NOCASE", (user["id"],)
        ).fetchall()
    ]
    return render_template(
        "account.html",
        github=github.connection(database, user["id"]),
        github_install_url=github.install_url(database),
        cloudflare_on=cloudflare_on,
        saas_target=cloudflare.cname_target(database) if cloudflare_on else None,
        notify_url=notifications.user_url(database, user["id"]),
        notify_prefs=prefs,
        notify_groups={group: label for group, label in notifications.GROUPS.items()
                       if group != "server" or user["is_admin"]},
        notify_on=bool(prefs["email"] and mail_ready) or bool(prefs["webhook"] and notifications.user_url(
            database, user["id"])),
        mail_ready=mail_ready,
        github_ready=github.connect_ready(database),
        has_password=accounts.has_password(user),
        claude_on=mcp_oauth.enabled(),
        claude_url=f"{mcp_oauth.base_url()}/mcp",
        claude_connections=mcp_oauth.connections(database, user["id"]),
        own_domains=own,
        domain_allowance=own_domains.allowance(database, user),
        point_to=dashboard_hostname(),
        app_caps=app_limits.caps(current_app.config, bool(user["is_admin"]), owner),
        custom_app_caps=not user["is_admin"] and (
            user["app_max_memory_mb"] is not None or user["app_max_cpus"] is not None
        ),
        title="Your account",
        user=user,
        plan=None if user["is_admin"] else plan_for(database, user),
        quota=quotas.summary(database, g.user["id"]),
        custom_limits=not user["is_admin"] and any(
            user[column] is not None for column in ("max_sites", "max_sources", "max_apps")
        ),
    )


def _own_domain(domain_id: int):
    """A domain on someone's own account, for its owner or a super admin
    (404 for anyone else, so it can't be found by guessing)."""
    domain = get_db().execute(
        "SELECT * FROM domains WHERE id = ? AND owner_user_id IS NOT NULL", (domain_id,)
    ).fetchone()
    if domain is None or not (g.user["is_admin"] or domain["owner_user_id"] == g.user["id"]):
        abort(404)
    return domain


@bp.get("/welcome")
@login_required
def welcome():
    """The getting-started guide: shown once after the first sign-in, and
    any time from Your account or the Docs. Opening it changes nothing."""
    database = get_db()
    user = g.user
    name = (user["display_name"] or "").split()
    first_name = name[0] if name else ((user["email"] or "").split("@")[0] or user["username"])
    return render_template(
        "welcome.html",
        title="Welcome",
        first_name=first_name,
        show_apps=can_host_apps(),
        apps_full=quotas.summary(database, user["id"])["apps"]["full"],
        github_ready=github.connect_ready(database),
        github=github.connection(database, user["id"]),
    )


@bp.post("/welcome/seen")
@login_required
def welcome_seen():
    """Get started / Skip for now: the guide isn't shown by itself again."""
    validate_csrf()
    database = get_db()
    database.execute(
        "UPDATE users SET welcomed_at = COALESCE(welcomed_at, CURRENT_TIMESTAMP) WHERE id = ?", (g.user["id"],)
    )
    database.commit()
    if request.form.get("go") == "start":
        return redirect(url_for("deployments.new_site"))
    return redirect(url_for("deployments.dashboard"))


@bp.post("/account/notifications")
@login_required
def save_own_notifications():
    """Your own webhook, and which messages go to it and which by email."""
    validate_csrf()
    database = get_db()
    back = redirect(url_for("deployments.account") + "#notifications")
    try:
        url = notifications.save_user_url(database, g.user, request.form.get("webhook_url", ""))
        if request.form.get("prefs") == "1":
            user = database.execute("SELECT * FROM users WHERE id = ?", (g.user["id"],)).fetchone()
            notifications.save_user_prefs(database, user, request.form, mailer.configured(database))
    except ValueError as exc:
        database.rollback()
        flash(str(exc), "error")
        return back
    database.commit()
    user = database.execute("SELECT * FROM users WHERE id = ?", (g.user["id"],)).fetchone()
    prefs = notifications.user_prefs(user)
    ways = [way for way, on in (("by webhook", bool(url and prefs["webhook"])), ("by email", bool(prefs["email"])))
            if on]
    if prefs["webhook"] and not url and request.form.get("prefs") == "1":
        flash("Saved. Add a webhook address too, or nothing goes to the webhook.", "warning")
    elif ways:
        flash(f"Your notifications are on ({' and '.join(ways)}). Press Send a test to check.", "success")
    else:
        flash("Your notifications are off.", "success")
    return back


@bp.post("/account/notifications/test")
@login_required
def test_own_notification():
    validate_csrf()
    database = get_db()
    back = redirect(url_for("deployments.account") + "#notifications")
    user = database.execute("SELECT * FROM users WHERE id = ?", (g.user["id"],)).fetchone()
    prefs = notifications.user_prefs(user)
    url = notifications.user_url(database, g.user["id"]) if prefs["webhook"] else ""
    email = user["email"] if prefs["email"] and mailer.configured(database) else ""
    if not url and not email:
        flash("Choose a way to get notifications (and save a webhook address for the webhook) first.", "error")
        return back
    sample = notifications.sample_site_down(database)
    if url:
        pinned = None
        try:
            if not g.user["is_admin"]:
                pinned = notifications.check_public(url)
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            delivered, outcome = notifications.deliver(url, app=current_app, pinned_ip=pinned, **sample)
            flash(f"Webhook test sent. {outcome}" if delivered else outcome, "success" if delivered else "error")
    if email:
        if accounts._limited("mail", f"test:{email}"):
            flash("Too many test emails. Try again in an hour.", "error")
        else:
            sent, outcome = notifications.send_email(current_app, email, sample)
            flash(f"Email test sent. {outcome}" if sent else outcome, "success" if sent else "error")
    return back


@bp.post("/account/domains")
@login_required
def add_own_domain():
    validate_csrf()
    database = get_db()
    try:
        own_domains.add(database, g.user, request.form.get("domain", ""))
    except ValueError as exc:
        flash(str(exc), "error")
    except sqlite3.IntegrityError:
        database.rollback()
        flash("That domain has already been added.", "error")
    else:
        database.commit()
        flash("Added. Now prove it's yours with the DNS record shown below.", "success")
    return redirect(url_for("deployments.account") + "#domains")


@bp.post("/account/domains/<int:domain_id>/verify")
@login_required
def verify_own_domain(domain_id):
    validate_csrf()
    database = get_db()
    domain = _own_domain(domain_id)
    ok, message = own_domains.verify(database, domain)
    database.commit()
    flash(message, "success" if ok else "error")
    return redirect(url_for("deployments.account") + "#domains")


@bp.post("/account/domains/<int:domain_id>/delete")
@login_required
def remove_own_domain(domain_id):
    validate_csrf()
    database = get_db()
    domain = _own_domain(domain_id)
    outcomes = own_domains.release(database, domain["id"], current_app.extensions.get("runtime_manager"))
    moved = own_domains.summary_outcomes(outcomes)
    flash(f"Removed {domain['name']}." + (f" {moved}." if moved else ""), "success")
    return redirect(url_for("deployments.account") + "#domains")


def _ssh_sources_to_check(database) -> list[dict]:
    """SSH sources owned by people who aren't super admins (added before only
    super admins could use the deploy key), for super admins to check."""
    rows = database.execute(
        """
        SELECT repositories.id, repositories.name, repositories.url,
               users.display_name AS owner_name, users.email AS owner_email
        FROM repositories JOIN users ON users.id = repositories.user_id
        WHERE users.is_admin = 0
        ORDER BY repositories.name COLLATE NOCASE
        """
    ).fetchall()
    return [dict(row) for row in rows if is_ssh_url(row["url"])]


def _ssh_refusal(database) -> str:
    """Why a non-super-admin can't use an SSH address, and what to do instead."""
    if github.connect_ready(database):
        return SSH_ADMIN_ONLY + " For a private GitHub repository, connect your GitHub account (Your account → GitHub) first."
    return SSH_ADMIN_ONLY + " For a private repository, ask an administrator."


def _lan_git_hosts() -> str:
    """The LAN Git servers super admins let everyone use (WEBMANAGER_LAN_GIT_HOSTS)."""
    return current_app.config.get("LAN_GIT_HOSTS") or ""


def _refuse_ssh(database, url: str):
    """Only super admins may use the server's deploy key, so only they may add
    SSH addresses. Checked before any Git command runs."""
    if is_ssh_url(url) and not g.user["is_admin"]:
        raise GitError(_ssh_refusal(database))


def _private_hint(database, url: str) -> str:
    """What to add when Git couldn't read a repository: Connect GitHub for
    github.com addresses when it's set up; else the deploy key for super
    admins, or an administrator for everyone else."""
    hint = github.failure_hint(database, g.user["id"], url)
    if hint or is_ssh_url(url):
        return hint
    if g.user["is_admin"]:
        return (" If it's private, use its SSH address (like git@github.com:you/project.git) and add the "
                "server's deploy key to it (Sources → Private repositories).")
    return " If it's private, ask an administrator."


def deploy_public_key() -> str | None:
    """The server's SSH public key that Git uses (in its HOME, the data
    folder), for people to add as a read-only deploy key. None if there's none."""
    import os

    home = Path(os.environ.get("HOME") or current_app.instance_path)
    for name in ("id_ed25519.pub", "id_ecdsa.pub", "id_rsa.pub"):
        try:
            key = (home / ".ssh" / name).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if key.startswith(("ssh-", "ecdsa-")) and len(key) < 2000 and "\n" not in key:
            return key
    return None


@bp.post("/sources/test")
@login_required
def test_source():
    """Can this server read a repository? Answers in plain words; as JSON for
    the Sources page's Test connection button, else as a message."""
    validate_csrf()
    url, branch_in_url = normalize_repo_url(request.form.get("repository_url", ""))
    branch = request.form.get("branch", "").strip() or branch_in_url
    try:
        if branch and len(branch) > 200:
            raise GitError("Branch names are at most 200 characters.")
        url = validate_repo_url(url)
        _refuse_ssh(get_db(), url)
        git_options = None if g.user["is_admin"] else check_repository_host(url, _lan_git_hosts())
        result = test_repository_access(url, branch, git_env=github.git_env_for(get_db(), g.user["id"], url),
                                        git_options=git_options)
        if not result["ok"]:
            result["message"] += _private_hint(get_db(), url)
        elif github.git_env_for(get_db(), g.user["id"], url):
            result["message"] = "Connected through your GitHub account. This server can read the repository."
    except GitError as exc:
        result = {"ok": False, "message": str(exc), "default_branch": None, "branches": []}
    result["url"] = display_repo_url(url) if url else ""
    result["branch"] = branch or result.get("default_branch")
    if request.accept_mimetypes.best == "application/json":
        return jsonify(result)
    flash(result["message"], "success" if result["ok"] else "error")
    return redirect(url_for("deployments.dashboard", view="sources") + "#connect")


@bp.post("/sources/deploy-key")
@login_required
def make_deploy_key():
    """Super admins: give the server an SSH key for private repositories."""
    validate_csrf()
    if not g.user["is_admin"]:
        abort(403)
    import os

    try:
        create_deploy_key(Path(os.environ.get("HOME") or current_app.instance_path))
    except GitError as exc:
        flash(f"Could not make the deploy key: {exc}", "error")
    else:
        flash("The server has a deploy key now. Add it to each private repository as a read-only deploy key.",
              "success")
    return redirect(url_for("deployments.dashboard", view="sources") + "#private")


@bp.get("/new")
@login_required
def new_site():
    """Step one of deploying anything: which repository."""
    database = get_db()
    repositories = database.execute(
        """
        SELECT * FROM repositories
        WHERE user_id = ? AND status IN ('ready', 'update_available')
        ORDER BY name COLLATE NOCASE
        """,
        (g.user["id"],),
    ).fetchall()
    return render_template(
        "new_site.html",
        title="New site",
        repositories=repositories,
        quota=quotas.summary(database, g.user["id"]),
        source_limit_error=None if g.user["is_admin"] else quotas.check(database, g.user["id"], "sources"),
        deploy_key=deploy_public_key() if g.user["is_admin"] else None,
        github=github.connection(database, g.user["id"]),
        github_ready=github.connect_ready(database),
    )


@bp.post("/repositories/<int:repository_id>/refresh")
@login_required
def refresh_repository(repository_id):
    validate_csrf()
    repository = owned_repository(repository_id, manage=True)
    recent = get_db().execute(
        """
        SELECT (julianday('now') - julianday(last_checked_at)) * 86400 AS age
        FROM repositories WHERE id = ?
        """,
        (repository_id,),
    ).fetchone()
    if (
        recent["age"] is not None
        and recent["age"] < REFRESH_COOLDOWN_SECONDS
        and repository["update_state"] != "failed"
    ):
        flash("Checked a moment ago; nothing new yet. Try again in a few seconds.", "info")
        return action_redirect("deployments.dashboard", view="sources")
    result = current_app.extensions["repository_refresh_manager"].refresh(repository_id)
    if result.status in {"applied", "current"}:
        flash(result.message, "success")
    elif result.status in {"available", "busy"}:
        flash(result.message, "warning")
    else:
        flash(f"Update check failed: {result.message}", "error")
    return action_redirect("deployments.dashboard", view="sources")


@bp.post("/repositories/<int:repository_id>/hook")
@login_required
def repository_hook(repository_id):
    """Create, replace or remove a source's deploy hook address."""
    validate_csrf()
    owned_repository(repository_id, manage=True)
    database = get_db()
    if request.form.get("action") == "remove":
        database.execute("UPDATE repositories SET hook_token = NULL WHERE id = ?", (repository_id,))
        flash("Deploy hook turned off. The old address no longer works.", "success")
    else:
        from .hooks import new_token

        database.execute(
            "UPDATE repositories SET hook_token = ? WHERE id = ?", (new_token(), repository_id)
        )
        flash("Deploy hook ready. Copy its address below and add it as a webhook where you push.", "success")
    database.commit()
    # Come back with this source (and its Deploy hook section) open.
    return redirect(
        url_for("deployments.dashboard", view="sources", hook=repository_id) + f"#source-{repository_id}",
        code=303,
    )


@bp.post("/repositories/<int:repository_id>/address")
@login_required
def change_repository_address(repository_id):
    """Point a source at its repository's new address (it moved or was
    renamed), keeping its sites, domains, settings and history. The new
    address is tested first; if this server can't read it, nothing changes."""
    validate_csrf()
    owned_repository(repository_id, manage=True)
    database = get_db()
    # No branch field (the Claude connector without one): keep the branch.
    branch = request.form.get("branch") if "branch" in request.form else None
    address = request.form.get("repository_url", "")
    try:
        _refuse_ssh(database, normalize_repo_url(address)[0])
        outcome = source_address.change_address(
            current_app, database, repository_id, address, branch, actor_is_admin=bool(g.user["is_admin"]))
    except GitError as exc:
        flash(f"The address was not changed: {exc}", "error")
    except source_address.AddressError as exc:
        flash(str(exc), "error")
    else:
        flash(outcome["message"], "success")
    return redirect(
        url_for("deployments.dashboard", view="sources", address=repository_id) + f"#source-{repository_id}",
        code=303,
    )


@bp.post("/repositories/<int:repository_id>/updates/force")
@login_required
def force_repository_update(repository_id):
    """Install the latest commit right away, skipping the safety checks that
    left this source showing "Update check failed" - an explicit override,
    not a normal check."""
    validate_csrf()
    owned_repository(repository_id, manage=True)
    result = current_app.extensions["repository_refresh_manager"].force_update(repository_id)
    if result.status in {"applied", "current"}:
        flash(result.message, "success")
    elif result.status == "busy":
        flash(result.message, "warning")
    else:
        flash(f"Could not force the update through: {result.message}", "error")
    return action_redirect("deployments.dashboard", view="sources")


@bp.post("/repositories/<int:repository_id>/schedule")
@login_required
def schedule_repository_refresh(repository_id):
    validate_csrf()
    repository = owned_repository(repository_id, manage=True)
    update_mode = request.form.get("update_mode", "approval")
    if update_mode not in {"approval", "auto"}:
        abort(400, "Unknown update mode.")

    if update_mode == "approval":
        # Checks never stop; owners are notified and approve each update.
        minutes = DEFAULT_CHECK_MINUTES
    else:
        raw_amount = request.form.get(
            "auto_update_every", request.form.get("auto_refresh_minutes", "")
        ).strip()
        unit = request.form.get("auto_update_unit", "minutes")
        if unit not in INTERVAL_UNITS:
            abort(400, "Unknown interval unit.")
        try:
            minutes = int(raw_amount) * INTERVAL_UNITS[unit]
        except ValueError:
            flash("Enter how often to update as a whole number.", "error")
            return action_redirect("deployments.dashboard", view="sources")
        if minutes < MIN_REFRESH_MINUTES or minutes > MAX_REFRESH_MINUTES:
            flash(
                f"Automatic updates must run between every {MIN_REFRESH_MINUTES} "
                f"minutes and every {format_interval(MAX_REFRESH_MINUTES)}.",
                "error",
            )
            return action_redirect("deployments.dashboard", view="sources")
    next_run = next_refresh_time(minutes)

    database = get_db()
    database.execute(
        """
        UPDATE repositories
        SET auto_refresh_minutes = ?, next_refresh_at = ?, update_mode = ?,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (minutes, next_run, update_mode, repository_id),
    )
    database.commit()
    if update_mode == "auto":
        flash(
            f"Updates will install automatically every {format_interval(minutes)}.",
            "success",
        )
    else:
        flash(
            "Automatic updates turned off. WebManager keeps checking every "
            f"{format_interval(minutes)} and will ask you to approve new versions.",
            "success",
        )
    if update_mode == "auto":
        result = current_app.extensions[
            "repository_refresh_manager"
        ].apply_pending(repository_id)
        if result.status == "applied":
            flash(result.message, "success")
        elif repository["pending_commit"] and result.status != "missing":
            flash(f"Could not apply pending update: {result.message}", "error")
    return action_redirect("deployments.dashboard", view="sources")


@bp.post("/repositories/<int:repository_id>/updates/approve")
@login_required
def approve_repository_update(repository_id):
    validate_csrf()
    owned_repository(repository_id, manage=True)
    result = current_app.extensions["repository_refresh_manager"].apply_pending(
        repository_id
    )
    if result.status == "applied":
        flash(result.message, "success")
    elif result.status == "busy":
        flash(result.message, "warning")
    else:
        flash(f"Could not apply update: {result.message}", "error")
    return action_redirect("deployments.dashboard", view="sources")


@bp.post("/repositories/<int:repository_id>/updates/discard")
@login_required
def discard_repository_update(repository_id):
    validate_csrf()
    owned_repository(repository_id, manage=True)
    result = current_app.extensions[
        "repository_refresh_manager"
    ].discard_pending(repository_id)
    flash(
        result.message,
        "warning" if result.status == "busy" else "success",
    )
    return action_redirect("deployments.dashboard", view="sources")


@bp.post("/repositories/<int:repository_id>/deploy")
@login_required
def deploy_repository(repository_id):
    validate_csrf()
    return _deploy_sites(repository_id, request.form)


def _deploy_sites(repository_id, form):
    repository = owned_repository(repository_id, manage=True)
    owner_id = repository["user_id"]
    database = get_db()
    requested_domain = form.get("domain_id", "").strip()
    if requested_domain:
        if not requested_domain.isdigit():
            abort(400, "Unknown domain.")
        domain = database.execute(
            "SELECT * FROM domains WHERE id = ?",
            (int(requested_domain),),
        ).fetchone()
    else:
        domain = default_domain(database)
    if requested_domain and domain is None:
        abort(400, "Unknown domain.")
    additional_domains = requested_additional_domains(
        database,
        domain["id"] if domain else None,
        form,
    )
    selected_domains = ([domain] if domain else []) + additional_domains
    hosting_mode = form.get("hosting_mode", "")
    use_domain_root = (
        hosting_mode == "root"
        or form.get("use_domain_root") == "on"
    )
    deployments = []
    selected_indexes = list(
        dict.fromkeys(
            value for value in form.getlist("selected") if value.isdigit()
        )
    )
    if form.get("multi_deploy") == "1" and not selected_indexes:
        flash("Select at least one site folder to deploy.", "error")
        return redirect(url_for("deployments.select_folder", repository_id=repository_id))
    if use_domain_root and len(selected_indexes) != 1:
        flash("Select exactly one site when hosting at the domain root.", "error")
        return redirect(url_for("deployments.select_folder", repository_id=repository_id))
    if use_domain_root and domain is None:
        flash("Select a public domain before using its root address.", "error")
        return redirect(url_for("deployments.select_folder", repository_id=repository_id))
    try:
        validate_site_domains(database, selected_domains, use_domain_root)
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("deployments.select_folder", repository_id=repository_id))
    if selected_indexes:
        for index in selected_indexes:
            deployments.append(
                {
                    "name": form.get(f"site_name_{index}", "").strip(),
                    "folder": form.get(f"folder_{index}", ""),
                    "spa_fallback": form.get(f"spa_fallback_{index}") == "on",
                    "slug": form.get(f"slug_{index}", "").strip().lower(),
                    "port": "",
                }
            )
    else:
        deployments.append(
            {
                "name": form.get("site_name", "").strip(),
                "folder": form.get("folder", ""),
                "spa_fallback": form.get("spa_fallback") == "on",
                "port": form.get("port", "").strip(),
            }
        )

    if not deployments or any(
        not valid_site_name(item["name"]) for item in deployments
    ):
        flash("Every selected site needs a name of 80 characters or fewer.", "error")
        return redirect(url_for("deployments.select_folder", repository_id=repository_id))

    if not g.user["is_admin"]:
        limit_error = quotas.check(database, owner_id, "sites", adding=len(deployments))
        if limit_error:
            flash(limit_error, "error")
            return redirect(url_for("deployments.select_folder", repository_id=repository_id))

    created = []
    for item in deployments:
        try:
            selected = resolve_folder(
                Path(repository["local_path"]),
                item["folder"],
            )
            index_files = {
                path.name.lower(): path.name
                for path in selected.iterdir()
                if path.is_file()
            }
            index_file = index_files.get("index.html") or index_files.get("index.htm")
            if not index_file:
                raise GitError(
                    f"{item['folder']} no longer contains an index page."
                )
            requested_port = int(item["port"]) if item["port"] else None
            port = allocate_port(
                database,
                current_app.config["SITE_PORT_MIN"],
                current_app.config["SITE_PORT_MAX"],
                requested_port,
            )
            if item.get("slug") and not use_domain_root:
                if not HOST_LABEL_RE.fullmatch(item["slug"]):
                    raise ValueError(
                        f"{item['slug']} is not a valid subdomain. Use letters, numbers, and dashes."
                    )
                if database.execute(
                    "SELECT 1 FROM sites WHERE slug = ?", (item["slug"],)
                ).fetchone():
                    raise ValueError(f"The subdomain {item['slug']} is already taken.")
                slug = item["slug"]
            else:
                slug = unique_slug(database, item["name"])
            hostnames = [
                selected_domain["name"]
                if use_domain_root
                else f"{slug}.{selected_domain['name']}"
                for selected_domain in selected_domains
            ]
            for hostname in hostnames:
                if domain_is_dashboard(database, hostname):
                    raise ValueError(
                        "The generated hostname is reserved for the WebManager dashboard."
                    )
                owner = hostname_owner(database, hostname)
                if owner:
                    raise ValueError(f"{hostname} is already used by {owner['name']}.")
            config = build_site_config(
                item["name"],
                selected,
                index_file,
                port,
                item["spa_fallback"],
                hostnames,
                current_app.config["SITE_GATEWAY_PORT"] if hostnames else None,
            )
            cursor = database.execute(
                """
                INSERT INTO sites (
                    user_id, repository_id, domain_id, use_domain_root,
                    name, slug, folder, document_root,
                    index_file, port, spa_fallback, nginx_config, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'stopped')
                """,
                (
                    owner_id,
                    repository_id,
                    domain["id"] if domain else None,
                    int(use_domain_root),
                    item["name"],
                    slug,
                    item["folder"],
                    str(selected),
                    index_file,
                    port,
                    int(item["spa_fallback"]),
                    config,
                ),
            )
            site_id = cursor.lastrowid
            database.executemany(
                """
                INSERT INTO site_domain_aliases (
                    site_id, domain_id, use_domain_root
                ) VALUES (?, ?, ?)
                """,
                (
                    (site_id, alias["id"], int(use_domain_root))
                    for alias in additional_domains
                ),
            )
            if not g.user["is_admin"]:
                limit_error = quotas.over_limit(database, owner_id, "sites")
                if limit_error:
                    raise ValueError(limit_error)
            database.commit()
        except sqlite3.IntegrityError:
            database.rollback()
            flash(f"Could not deploy {item['name']}: {JUST_TAKEN}", "error")
            continue
        except (GitError, RuntimeErrorDetail, ValueError) as exc:
            database.rollback()
            flash(f"Could not deploy {item['name']}: {exc}", "error")
            continue

        created.append(
            {
                "id": site_id,
                "slug": slug,
                "port": port,
                "name": item["name"],
                "domain_id": domain["id"] if domain else None,
                "domain_name": domain["name"] if domain else None,
                "use_domain_root": int(use_domain_root),
            }
        )
        try:
            current_app.extensions["runtime_manager"].start_site(site_id)
        except RuntimeErrorDetail as exc:
            flash(f"{item['name']} was created, but hosting failed: {exc}", "warning")

    if not created:
        return redirect(url_for("deployments.select_folder", repository_id=repository_id))
    if len(created) == 1:
        deployed = created[0]
        flash(
            f"Site deployed at {site_public_url(deployed)}.",
            "success",
        )
        return redirect(url_for("deployments.site_detail", site_id=deployed["id"]))
    flash(
        f"Deployed {len(created)} sites from {repository['name']}.",
        "success",
    )
    return action_redirect("deployments.dashboard", view="sites")


@bp.post("/repositories/<int:repository_id>/deploy-app")
@login_required
def deploy_app(repository_id):
    validate_csrf()
    return _deploy_app(repository_id, request.form)


def _deploy_app(repository_id, form):
    repository = owned_repository(repository_id, manage=True)
    back = redirect(url_for("deployments.select_folder", repository_id=repository_id))
    if not can_host_apps():
        abort(403)
    runtime = current_app.extensions["runtime_manager"]
    ready, message = runtime.apps_status()
    if not ready:
        flash(message, "error")
        return back
    database = get_db()
    owner_id = repository["user_id"]
    if not g.user["is_admin"]:
        for kind in ("sites", "apps"):
            limit_error = quotas.check(database, owner_id, kind)
            if limit_error:
                flash(limit_error, "error")
                return back

    name = form.get("site_name", "").strip()
    use_domain_root = form.get("use_domain_root") == "on"
    if not valid_site_name(name):
        flash("Give the app a name of 80 characters or fewer.", "error")
        return back
    if use_domain_root:
        # No subdomain is used; the slug is only an internal identifier.
        slug = unique_slug(database, name)
    else:
        slug = form.get("slug", "").strip().lower() or slugify(name)
        if not HOST_LABEL_RE.fullmatch(slug):
            flash("Use lowercase letters, numbers, and dashes for the subdomain.", "error")
            return back
        if database.execute("SELECT 1 FROM sites WHERE slug = ?", (slug,)).fetchone():
            flash(f"The subdomain {slug} is already taken.", "error")
            return back
    raw_domain = form.get("domain_id", "").strip()
    domain = (
        database.execute("SELECT * FROM domains WHERE id = ?", (int(raw_domain),)).fetchone()
        if raw_domain.isdigit()
        else default_domain(database)
    )
    if domain is None:
        flash("Apps need a public domain. Ask an administrator to add one under Domains.", "error")
        return back
    try:
        validate_site_domains(database, [domain], use_domain_root)
        hostname = domain["name"] if use_domain_root else f"{slug}.{domain['name']}"
        if domain_is_dashboard(database, hostname):
            raise ValueError("That hostname is reserved for the WebManager dashboard.")
        owner = hostname_owner(database, hostname)
        if owner:
            raise ValueError(f"{hostname} is already used by {owner['name']}.")
        folder = form.get("folder", ".")
        selected = resolve_folder(Path(repository["local_path"]), folder)
        manifest = app_support.load_manifest(selected, current_app.config["APP_DEFAULT_MEMORY_MB"])
        port = allocate_port(
            database,
            current_app.config["SITE_PORT_MIN"],
            current_app.config["SITE_PORT_MAX"],
        )
        cursor = database.execute(
            """
            INSERT INTO sites (
                user_id, repository_id, domain_id, use_domain_root, name, slug,
                folder, document_root, index_file, port, spa_fallback,
                nginx_config, status, kind
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?, 0, '', 'stopped', 'app')
            """,
            (
                owner_id, repository_id, domain["id"], int(use_domain_root), name, slug,
                folder, str(selected), port,
            ),
        )
        if not g.user["is_admin"]:
            for kind in ("sites", "apps"):
                limit_error = quotas.over_limit(database, owner_id, kind)
                if limit_error:
                    raise ValueError(limit_error)
        database.commit()
    except sqlite3.IntegrityError:
        database.rollback()
        flash(f"Could not deploy the app: {JUST_TAKEN}", "error")
        return back
    except (GitError, ValueError, RuntimeErrorDetail) as exc:
        database.rollback()
        flash(f"Could not deploy the app: {exc}", "error")
        return back

    site_id = cursor.lastrowid
    missing = [v["name"] for v in manifest["env"] if v["required"] and v["default"] is None]
    if missing:
        flash(
            f"{name} was created. Fill in the required settings ({', '.join(missing)}), then save to start it.",
            "warning",
        )
        return redirect(url_for("deployments.app_variables", site_id=site_id))
    runtime.start_app_async(site_id)
    flash(f"Building and starting {name}. This page updates when it's ready.", "success")
    return redirect(url_for("deployments.site_detail", site_id=site_id))


@bp.post("/repositories/<int:repository_id>/deploy-choice")
@login_required
def deploy_choice(repository_id):
    """The New site page's one form: whatever was picked (a site folder or an
    app), one name, one address."""
    validate_csrf()
    owned_repository(repository_id, manage=True)  # before anything else
    kind, _sep, folder = request.form.get("choice", "").partition(":")
    name = request.form.get("site_name", "").strip()
    slug = request.form.get("slug", "").strip().lower()
    domain_id = request.form.get("domain_id", "").strip()
    at_root = request.form.get("use_domain_root") == "on"
    response = _deploy_choice(repository_id, kind, folder, name, slug, domain_id, at_root)
    back_to = url_for("deployments.select_folder", repository_id=repository_id)
    if urlsplit(getattr(response, "location", "") or "").path == back_to:
        # Refused: the page shows the form again with what was typed (select_folder pops it).
        session["deploy_draft"] = {
            "repository_id": repository_id,
            "choice": request.form.get("choice", "")[:600],
            "site_name": name[:80],
            "slug": slug[:48],
            "domain_id": domain_id[:20],
            "use_domain_root": at_root,
            "spa_fallback": request.form.get("spa_fallback") == "on",
            "additional_domain_ids": [value[:20] for value in request.form.getlist("additional_domain_ids")[:50]],
        }
    return response


def _deploy_choice(repository_id, kind, folder, name, slug, domain_id, at_root):
    if kind == "app":
        return _deploy_app(repository_id, MultiDict([
            ("folder", folder), ("site_name", name), ("slug", slug), ("domain_id", domain_id),
            *([("use_domain_root", "on")] if at_root else []),
        ]))
    if kind == "site":
        return _deploy_sites(repository_id, MultiDict([
            ("multi_deploy", "1"), ("selected", "0"), ("folder_0", folder), ("site_name_0", name),
            ("slug_0", slug), ("domain_id", domain_id),
            ("hosting_mode", "root" if at_root else "subdomain"),
            *([("spa_fallback_0", "on")] if request.form.get("spa_fallback") == "on" else []),
            *(("additional_domain_ids", value) for value in request.form.getlist("additional_domain_ids")),
        ]))
    flash("Choose what to deploy.", "error")
    return redirect(url_for("deployments.select_folder", repository_id=repository_id))


@bp.route("/sites/<int:site_id>/variables", methods=("GET", "POST"))
@login_required
def app_variables(site_id):
    site = owned_site(site_id, manage=True)
    if site["kind"] != "app":
        abort(404)
    manifest, manifest_error = app_manifest(site)
    secret_key = current_app.config["SECRET_KEY"]
    try:
        stored = app_support.decrypt_env(site["app_env"], secret_key)
        decrypt_error = None
    except app_support.AppError as exc:
        stored, decrypt_error = {}, str(exc)
    errors = []
    if request.method == "POST" and manifest:
        validate_csrf()
        updated = {}
        for variable in manifest["env"]:
            name = variable["name"]
            raw = request.form.get(f"var_{name}", "")
            if variable["secret"]:
                if request.form.get(f"clear_{name}") == "on":
                    continue
                value = raw if raw != "" else stored.get(name, "")
            else:
                value = raw.strip()
            if value == "":
                continue
            problem = app_support.validate_value(name, value, variable)
            if problem:
                errors.append(problem)
            updated[name] = value
        missing = [
            v["name"]
            for v in manifest["env"]
            if v["required"] and not updated.get(v["name"]) and v["default"] is None
        ]
        if missing:
            errors.append(f"Required: {', '.join(missing)}.")
        if not errors:
            database = get_db()
            database.execute(
                "UPDATE sites SET app_env = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (app_support.encrypt_env(updated, secret_key), site_id),
            )
            database.commit()
            runtime = current_app.extensions["runtime_manager"]
            container_runtime = runtime.container_runtime
            never_started = container_runtime is not None and container_runtime.inspect(
                container_runtime.container_name(site_id)
            ) is None
            # Restart running/failed apps; start brand-new ones. A deliberately
            # stopped app stays stopped.
            if site["status"] in ("running", "error", "starting") or (
                site["status"] == "stopped" and never_started
            ):
                if runtime.start_app_async(site_id, force=True):
                    flash("Settings saved. Restarting the app with the new values.", "success")
                else:
                    flash("Settings saved. The app is busy; restart it when the current operation finishes.", "warning")
            else:
                flash("Settings saved.", "success")
            return redirect(url_for("deployments.site_detail", site_id=site_id))
        for problem in errors:
            flash(problem, "error")
        stored = {**stored, **{k: v for k, v in updated.items()}}
    return render_template(
        "app_variables.html",
        title=f"Variables for {site['name']}",
        site=site,
        manifest=manifest,
        manifest_error=manifest_error,
        decrypt_error=decrypt_error,
        stored=stored,
    ), (422 if errors else 200)


@bp.route("/sites/<int:site_id>/resources", methods=("GET", "POST"))
@login_required
def app_resources(site_id):
    """How much memory, CPU and how many processes this app's container gets."""
    site = owned_site(site_id, manage=True)
    if site["kind"] != "app":
        abort(404)
    manifest, _manifest_error = app_manifest(site)
    manifest_memory = manifest["memory_mb"] if manifest else None
    config = current_app.config
    is_admin_user = bool(g.user["is_admin"])
    # The owner's plan (or custom caps) bound what anyone but a super admin sets.
    owner = app_limits.owner_caps(get_db(), site["user_id"], config)
    limits_cap = app_limits.caps(config, is_admin_user, owner)
    default_values = app_limits.defaults(config, manifest_memory, owner)
    current = {
        "memory_mb": site["app_memory_mb"],
        "cpus": site["app_cpus"],
        "pids": site["app_pids"],
    }
    shown = dict(current)
    problems = []
    if request.method == "POST":
        validate_csrf()
        if request.form.get("reset") == "1":
            values, problems = {"memory_mb": None, "cpus": None, "pids": None}, []
        else:
            values, problems = app_limits.parse_form(request.form, current, limits_cap)
        shown = values
        if not problems:
            database = get_db()
            database.execute(
                """
                UPDATE sites SET app_memory_mb = ?, app_cpus = ?, app_pids = ?,
                       updated_at = CURRENT_TIMESTAMP WHERE id = ?
                """,
                (values["memory_mb"], values["cpus"], values["pids"], site_id),
            )
            database.commit()
            outcome = current_app.extensions["runtime_manager"].apply_app_limits(site_id)
            flash(
                {
                    "applied": "Saved. The new limits are in effect now; the app did not restart.",
                    "restarting": "Saved. This container runtime can't change limits on a running app, so it is restarting to apply them.",
                    "busy": "Saved. The app is busy starting; restart it to be sure it uses the new limits.",
                    "saved": "Saved. They apply the next time the app starts.",
                }[outcome],
                "warning" if outcome == "busy" else "success",
            )
            return redirect(url_for("deployments.site_detail", site_id=site_id))
        for problem in problems:
            flash(problem, "error")
        # Show what was typed, so it can be corrected instead of typed again.
        shown = {key: request.form.get(key, "").strip()[:20] or None for key in current}
    runtime = current_app.extensions["runtime_manager"]
    container_runtime = runtime.container_runtime
    live = (
        runtime.usage.latest().get(container_runtime.container_name(site_id))
        if container_runtime is not None and site["status"] == "running"
        else None
    )
    allocation = None
    if is_admin_user:
        app_sites = get_db().execute("SELECT * FROM sites WHERE kind = 'app'").fetchall()
        allocation = app_limits.allocation(app_sites, config)
    # Set before the owner's plan was lowered: it keeps running as it is, but
    # can only be brought down (parse_form refuses a new value over the cap).
    over_cap = {
        key: current[key]
        for key in ("memory_mb", "cpus")
        if current[key] is not None and float(current[key]) > float(limits_cap[key])
    }
    return render_template(
        "app_resources.html",
        title=f"Resources for {site['name']}",
        over_cap=over_cap,
        site=site,
        shown=shown,
        defaults=default_values,
        caps=limits_cap,
        host=app_limits.host_capacity(),
        live=live,
        allocation=allocation,
        is_admin_user=is_admin_user,
        min_memory=app_support.MIN_MEMORY_MB,
        min_cpus=app_support.MIN_CPUS,
        min_pids=app_support.MIN_PIDS,
    ), (422 if problems else 200)


@bp.get("/docs")
@login_required
def docs():
    from .plans import plan_for

    database = get_db()
    user = database.execute("SELECT * FROM users WHERE id = ?", (g.user["id"],)).fetchone()
    owner = app_limits.owner_caps(database, user["id"], current_app.config)
    return render_template(
        "docs.html",
        title="Docs",
        examples=doc_examples(),
        github=github.connection(database, user["id"]),
        cloudflare_on=cloudflare.enabled(database),
        saas_target=cloudflare.cname_target(database) if cloudflare.enabled(database) else None,
        github_install_url=github.install_url(database),
        github_ready=github.connect_ready(database),
        quota=quotas.summary(database, user["id"]),
        app_caps=app_limits.caps(current_app.config, bool(user["is_admin"]), owner),
        app_defaults=app_limits.defaults(current_app.config, None, owner),
        plan=None if user["is_admin"] else plan_for(database, user),
        custom_limits=not user["is_admin"] and any(
            user[column] is not None for column in (
                "max_sites", "max_sources", "max_apps", "app_max_memory_mb", "app_max_cpus",
                "can_add_domains", "max_domains")
        ),
        domain_allowance=own_domains.allowance(database, user),
        site_domains=available_domains(database),
        point_to=dashboard_hostname(),
        max_repository_mb=int(current_app.config.get("MAX_REPOSITORY_BYTES") or 0) // (1024 * 1024),
        apps_enabled=bool(current_app.config.get("APPS_ENABLED")),
        can_host_apps=can_host_apps(),
        deploy_key=deploy_public_key() if g.user["is_admin"] else None,
        mesh_configured=bool(current_app.extensions["mesh_hub"].urls),
        replica_configured=current_app.extensions["replication_manager"].is_replica,
    )


EXAMPLES_ROOT = Path(__file__).resolve().parent / "doc_examples"
EXAMPLE_ORDER = {
    "static": ("index.html", "about/index.html", "404.html", "style.css"),
    "node": ("Dockerfile", "webmanager.json", "server.js", "package.json", ".dockerignore"),
    "python": ("Dockerfile", "webmanager.json", "app.py", "requirements.txt", ".dockerignore"),
}


def doc_examples() -> dict:
    """{"static"|"node"|"python": [(path, text)]}: the example projects in
    webmanager/doc_examples, shown on the Docs page exactly as tested."""
    examples = {}
    for name, files in EXAMPLE_ORDER.items():
        examples[name] = []
        for relative in files:
            try:
                examples[name].append((relative, (EXAMPLES_ROOT / name / relative).read_text(encoding="utf-8")))
            except OSError:
                continue
    return examples


def _access_reason(database, site) -> str | None:
    """For someone who doesn't own a site: one line saying why they have
    access ("Shared with you by Sam", "Through the Design admin team")."""
    if site["user_id"] == g.user["id"]:
        return None
    from .access_control import site_access_sources

    sources = site_access_sources(database, g.user["id"]).get(site["id"])
    if sources:
        return "; ".join(source["text"] for source in sources) + "."
    if g.user["is_admin"]:
        return "You're a super admin, so you can manage every site."
    return "Your access covers every site."


def _admin_access(database, site_id) -> list[dict]:
    """Who an administrator gave access to this site (site and pool access),
    for the owner's Sharing card, read-only."""
    from .access_control import LEVEL_LABELS

    rows = database.execute(
        """
        SELECT site_acl.role, groups.name AS group_name, NULL AS pool_name,
               users.display_name, users.email, users.username
        FROM site_acl LEFT JOIN groups ON groups.id = site_acl.group_id
        LEFT JOIN users ON users.id = site_acl.user_id
        WHERE site_acl.site_id = :site
        UNION ALL
        SELECT pool_acl.role, groups.name, pools.name, users.display_name, users.email, users.username
        FROM pool_acl JOIN pool_sites ON pool_sites.pool_id = pool_acl.pool_id
        JOIN pools ON pools.id = pool_acl.pool_id
        LEFT JOIN groups ON groups.id = pool_acl.group_id
        LEFT JOIN users ON users.id = pool_acl.user_id
        WHERE pool_sites.site_id = :site
        """,
        {"site": site_id},
    ).fetchall()
    return [
        {"group": row["group_name"], "pool": row["pool_name"],
         "person": row["display_name"] or row["email"] or row["username"],
         "level": LEVEL_LABELS[2 if row["role"] == "operator" else 1]}
        for row in rows
    ]


@bp.get("/sites/<int:site_id>")
@login_required
def site_detail(site_id):
    site = owned_site(site_id)
    database = get_db()
    hostname = site_hostname(database, site) or request_hostname()
    hostnames = site_hostnames(database, site) or [hostname]
    manifest = app_manifest(site)[0] if site["kind"] == "app" else None
    return render_template(
        "site_detail.html",
        title=site["name"],
        site=site,
        host=request_hostname(),
        public_url=site_public_url(site),
        public_urls=site_public_urls(site),
        site_public_scheme=current_app.config["SITE_PUBLIC_SCHEME"],
        nginx_available=bool(current_app.extensions["runtime_manager"].nginx_binary),
        can_manage=can_manage_site(site, database),
        can_delete=can_delete_site(site, database),
        can_manage_repository=can_manage_resource(site["user_id"]),
        can_share=sharing.can_share(site),
        shares=sharing.shares_of(database, site_id) if sharing.can_share(site) else [],
        share_teams=[team for team in sharing.teams_for(database, site["user_id"])] if sharing.can_share(site) else [],
        share_roles=sharing.ROLES,
        my_share_level=None if can_manage_resource(site["user_id"]) else
        site_access_levels(database, g.user["id"]).get(site_id),
        access_reason=_access_reason(database, site),
        admin_access=_admin_access(database, site_id) if sharing.can_share(site) else [],
        routing=site_routing_details(site),
        domain_summary=site_domain_summary(site),
        attention_reasons=site_attention_reasons(site, pending_update=can_manage_resource(site["user_id"])),
        # The alert at the top: the approval panel right below it already says an update is waiting.
        alert_reasons=site_attention_reasons(site, pending_update=False),
        update_display=repository_update_display(site),
        site_log=recent_site_log(site_id),
        app=(
            current_app.extensions["runtime_manager"].app_details(site)
            if site["kind"] == "app"
            else None
        ),
        app_manifest=manifest,
        uptime=uptime_summary(database, site_id),
        app_limits=(
            app_limits.effective(
                site, current_app.config, (manifest or {}).get("memory_mb"),
                app_limits.owner_caps(database, site["user_id"], current_app.config),
            )
            if manifest is not None or site["kind"] == "app"
            else None
        ),
        analytics=aggregate_analytics(
            Path(current_app.config["NGINX_ROOT"]) / "access.log",
            {site["id"]: hostnames},
            30,
        ),
    )


@bp.get("/sites/<int:site_id>/status.json")
@login_required
def site_status_json(site_id):
    """Live container status/usage for the app page, polled every few seconds."""
    site = owned_site(site_id)
    if site["kind"] != "app":
        abort(404)
    runtime = current_app.extensions["runtime_manager"]
    response = jsonify(runtime.app_status(site))
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/apps/stats.json")
@login_required
def apps_stats_json():
    """Live CPU/memory for the signed-in user's Apps view, polled every few seconds."""
    database = get_db()
    sites, _show_all = visible_sites(database)
    app_ids = [site["id"] for site in sites if site["kind"] == "app"]
    runtime = current_app.extensions["runtime_manager"]
    stats = runtime.stats_for_sites(app_ids)
    response = jsonify({str(site_id): value for site_id, value in stats.items()})
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/sites/<int:site_id>/settings", methods=("GET", "POST"))
@login_required
def site_settings(site_id):
    site = owned_site(site_id, manage=True)
    database = get_db()
    repository = database.execute(
        "SELECT * FROM repositories WHERE id = ?",
        (site["repository_id"],),
    ).fetchone()
    candidates = find_index_folders(Path(repository["local_path"]))
    domains = available_domains(database)
    current_domain = None
    current_domain_blocked = False
    alias_bindings = [
        binding
        for binding in site_domain_bindings(database, site)
        if not binding["is_primary"]
    ]
    current_bindings = {
        binding["domain_id"]: binding
        for binding in site_domain_bindings(database, site)
        if binding["domain_id"]
    }
    alias_domain_ids = {binding["domain_id"] for binding in alias_bindings}
    alias_bindings_by_id = {
        binding["domain_id"]: binding for binding in alias_bindings
    }
    if site["domain_id"]:
        current_domain = database.execute(
            "SELECT * FROM domains WHERE id = ?",
            (site["domain_id"],),
        ).fetchone()
        current_domain_blocked = bool(
            current_domain
            and domain_is_blocked(
                current_domain["name"],
                blocked_domain_names(database),
            )
        )
        if current_domain and all(
            domain["id"] != current_domain["id"] for domain in domains
        ):
            domains.append(current_domain)
    for binding in alias_bindings:
        if all(domain["id"] != binding["domain_id"] for domain in domains):
            alias_domain = database.execute(
                "SELECT * FROM domains WHERE id = ?",
                (binding["domain_id"],),
            ).fetchone()
            if alias_domain:
                domains.append(alias_domain)
    if request.method == "POST":
        validate_csrf()
        name = request.form.get("name", "").strip()
        # An empty box, or the address the site already has, keeps that
        # address exactly: it is live, and must not change because the name did
        # (or because an old address wouldn't be chosen the same way today).
        typed_slug = request.form.get("slug", "").strip()
        slug = site["slug"] if typed_slug in ("", site["slug"]) else slugify(typed_slug)
        folder = request.form.get("folder", "")
        spa_fallback = request.form.get("spa_fallback") == "on"
        hosting_mode = request.form.get("hosting_mode", "")
        use_domain_root = (
            hosting_mode == "root"
            or request.form.get("use_domain_root") == "on"
        )
        domain = None
        if "domain_id" in request.form:
            raw_domain_id = request.form.get("domain_id", "").strip()
            if raw_domain_id:
                if not raw_domain_id.isdigit():
                    abort(400, "Unknown domain.")
                domain = database.execute(
                    "SELECT * FROM domains WHERE id = ?",
                    (int(raw_domain_id),),
                ).fetchone()
                if domain is None:
                    abort(400, "Unknown domain.")
                if (
                    domain_is_blocked(
                        domain["name"],
                        blocked_domain_names(database),
                    )
                    and domain["id"] != site["domain_id"]
                ):
                    flash(
                        "The selected domain is blocked by an administrator.",
                        "error",
                    )
                    return redirect(
                        url_for("deployments.site_settings", site_id=site_id)
                    )
        elif site["domain_id"]:
            domain = database.execute(
                "SELECT * FROM domains WHERE id = ?",
                (site["domain_id"],),
            ).fetchone()
        else:
            domain = default_domain(database)
        try:
            requested_aliases = requested_alias_bindings(
                database,
                domain["id"] if domain else None,
                slug,
                legacy_use_domain_root=use_domain_root,
            )
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(
                url_for("deployments.site_settings", site_id=site_id),
                code=303,
            )
        selected_bindings = (
            [
                {
                    "domain": domain,
                    "use_domain_root": use_domain_root,
                    "hostname_prefix": None,
                }
            ]
            if domain
            else []
        ) + requested_aliases
        try:
            port = int(request.form.get("port", ""))
        except ValueError:
            port = -1
        is_app = site["kind"] == "app"
        if is_app:
            # Apps keep their folder and internal port; only name/address change.
            port = site["port"]
            folder = site["folder"]
            spa_fallback = False
            if domain is None:
                flash("Apps need a public domain.", "error")
                return redirect(url_for("deployments.site_settings", site_id=site_id), code=303)

        if not valid_site_name(name):
            flash("Site name is required and must be 80 characters or fewer.", "error")
        elif port < current_app.config["SITE_PORT_MIN"] or port > current_app.config["SITE_PORT_MAX"]:
            flash(
                f"Port must be between {current_app.config['SITE_PORT_MIN']} "
                f"and {current_app.config['SITE_PORT_MAX']}.",
                "error",
            )
        elif port != site["port"] and (
            database.execute(
                "SELECT 1 FROM sites WHERE port = ? AND id != ?",
                (port, site_id),
            ).fetchone()
            or not port_is_available(port)
        ):
            flash(f"Port {port} is already in use.", "error")
        elif use_domain_root and domain is None:
            flash("Select a public domain before using its root address.", "error")
        elif domain is None and requested_aliases:
            flash(
                "Choose a primary public domain before adding domain aliases.",
                "error",
            )
        else:
            try:
                validate_site_bindings(
                    database,
                    selected_bindings,
                    slug,
                    exclude_site_id=site_id,
                    allowed_blocked_domain_ids=current_bindings,
                )
                selected = resolve_folder(Path(repository["local_path"]), folder)
                if is_app:
                    index_file = ""
                else:
                    index_files = {
                        path.name.lower(): path.name
                        for path in selected.iterdir()
                        if path.is_file()
                    }
                    index_file = index_files.get("index.html") or index_files.get("index.htm")
                    if not index_file:
                        raise GitError("The selected folder does not contain an index page.")
                if slug != site["slug"] and database.execute(
                    "SELECT 1 FROM sites WHERE slug = ? AND id != ?",
                    (slug, site_id),
                ).fetchone():
                    raise ValueError(
                        f"The subdomain {slug} is already used by another site. Pick a different one."
                    )
                if slug != site["slug"]:
                    slug = unique_slug(database, slug, exclude_site_id=site_id)
                site_stub = {"slug": slug}
                hostnames = [
                    binding_hostname(
                        site_stub,
                        {
                            "domain": binding["domain"]["name"],
                            "use_domain_root": binding["use_domain_root"],
                            "hostname_prefix": binding.get("hostname_prefix"),
                        },
                    )
                    for binding in selected_bindings
                ]
                blocked = blocked_domain_names(database)
                for binding, hostname in zip(selected_bindings, hostnames):
                    selected_domain = binding["domain"]
                    previous = current_bindings.get(selected_domain["id"])
                    if (
                        previous
                        and domain_is_blocked(selected_domain["name"], blocked)
                    ):
                        previous_hostname = binding_hostname(site, previous)
                        if hostname != previous_hostname:
                            raise GitError(
                                "The current domain is blocked. Keep the existing "
                                "public hostname or move the site to an allowed domain."
                            )
                if is_app:
                    config = build_app_config(
                        name, port, hostnames, current_app.config["SITE_GATEWAY_PORT"]
                    )
                else:
                    config = build_site_config(
                        name,
                        selected,
                        index_file,
                        port,
                        spa_fallback,
                        hostnames,
                        current_app.config["SITE_GATEWAY_PORT"] if hostnames else None,
                    )
                database.execute(
                    """
                    UPDATE sites
                    SET domain_id = ?, use_domain_root = ?, name = ?, slug = ?,
                        folder = ?, document_root = ?,
                        index_file = ?, port = ?, spa_fallback = ?,
                        nginx_config = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (
                        domain["id"] if domain else None,
                        int(use_domain_root),
                        name,
                        slug,
                        folder,
                        str(selected),
                        index_file,
                        port,
                        int(spa_fallback),
                        config,
                        site_id,
                    ),
                )
                database.execute(
                    "DELETE FROM site_domain_aliases WHERE site_id = ?",
                    (site_id,),
                )
                database.executemany(
                    """
                    INSERT INTO site_domain_aliases (
                        site_id, domain_id, use_domain_root, hostname_prefix
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        (
                            site_id,
                            alias["domain"]["id"],
                            int(alias["use_domain_root"]),
                            alias.get("hostname_prefix"),
                        )
                        for alias in requested_aliases
                    ),
                )
                database.commit()
            except (GitError, ValueError, sqlite3.IntegrityError) as exc:
                database.rollback()
                flash(f"Could not save site settings: {exc}", "error")
            else:
                runtime = current_app.extensions["runtime_manager"]
                if is_app and site["status"] == "running":
                    runtime.start_app_async(site_id, force=True)
                    flash("Settings saved. Restarting the app with its new address.", "success")
                    return redirect(url_for("deployments.site_detail", site_id=site_id))
                if site["status"] == "running":
                    try:
                        runtime.restart_site(site_id)
                    except RuntimeErrorDetail as exc:
                        flash(f"Settings saved, but restart failed: {exc}", "warning")
                    else:
                        flash("Site settings saved and the site restarted.", "success")
                else:
                    try:
                        if runtime.nginx_binary:
                            runtime.apply_nginx_configs()
                        else:
                            runtime.sync_nginx_configs()
                    except RuntimeErrorDetail as exc:
                        flash(f"Settings saved, but Nginx sync failed: {exc}", "warning")
                    else:
                        flash("Site settings saved.", "success")
                return redirect(url_for("deployments.site_detail", site_id=site_id))
        # Validation failed: show the form again with what was typed rather
        # than throwing the edits away.
        form_site = dict(site)
        form_site.update(
            name=name or site["name"],
            slug=request.form.get("slug", "").strip() or site["slug"],
            folder=folder or site["folder"],
            port=port if port > 0 else site["port"],
            spa_fallback=int(spa_fallback),
            use_domain_root=int(use_domain_root),
            domain_id=domain["id"] if domain else None,
        )
        status_code = 422
    else:
        form_site = site
        status_code = 200

    return render_template(
        "site_settings.html",
        title=f"Settings for {site['name']}",
        site=form_site,
        candidates=candidates,
        port_min=current_app.config["SITE_PORT_MIN"],
        port_max=current_app.config["SITE_PORT_MAX"],
        site_domains=domains,
        current_domain_blocked=current_domain_blocked,
        alias_domain_ids=alias_domain_ids,
        alias_bindings_by_id=alias_bindings_by_id,
        site_public_scheme=current_app.config["SITE_PUBLIC_SCHEME"],
    ), status_code


@bp.post("/sites/<int:site_id>/start")
@login_required
def start_site(site_id):
    validate_csrf()
    site = owned_site(site_id, manage=True)
    runtime = current_app.extensions["runtime_manager"]
    if site["kind"] == "app":
        if runtime.start_app_async(site_id):
            flash("Starting the app. This page updates when it's ready.", "success")
        else:
            flash("The app is already starting or updating.", "warning")
        return action_redirect("deployments.site_detail", site_id=site_id)
    try:
        backend = runtime.start_site(site_id)
    except RuntimeErrorDetail as exc:
        flash(f"Could not start site: {exc}", "error")
    else:
        flash(f"Site started with {backend}.", "success")
    return action_redirect("deployments.site_detail", site_id=site_id)


@bp.post("/sites/<int:site_id>/stop")
@login_required
def stop_site(site_id):
    validate_csrf()
    site = owned_site(site_id, manage=True)
    try:
        current_app.extensions["runtime_manager"].stop_site(site_id)
    except RuntimeErrorDetail as exc:
        flash(f"Could not stop site: {exc}", "error")
    else:
        flash(f"{'App' if site['kind'] == 'app' else 'Site'} stopped.", "success")
    return action_redirect("deployments.site_detail", site_id=site_id)


@bp.post("/sites/<int:site_id>/restart")
@login_required
def restart_site(site_id):
    validate_csrf()
    site = owned_site(site_id, manage=True)
    runtime = current_app.extensions["runtime_manager"]
    if site["kind"] == "app":
        if runtime.start_app_async(site_id, force=True):
            flash("Restarting the app. This page updates when it's ready.", "success")
        else:
            flash("The app is already starting or updating.", "warning")
        return action_redirect("deployments.site_detail", site_id=site_id)
    try:
        runtime.restart_site(site_id)
    except RuntimeErrorDetail as exc:
        flash(f"Could not restart site: {exc}", "error")
    else:
        flash("Site restarted.", "success")
    return action_redirect("deployments.site_detail", site_id=site_id)


@bp.route("/sites/<int:site_id>/config", methods=("GET", "POST"))
@login_required
def edit_config(site_id):
    site = owned_site(site_id, manage=True)
    if site["kind"] == "app":
        flash("Apps use a managed proxy configuration that can't be edited.", "info")
        return redirect(url_for("deployments.site_detail", site_id=site_id))
    if request.method == "POST":
        validate_csrf()
        config = request.form.get("nginx_config", "")
        def rejected(message):
            flash(message, "error")
            return render_template(
                "config_editor.html",
                title=f"Edit {site['name']}",
                site=site,
                submitted_config=config,
            ), 422

        if len(config.encode("utf-8")) > 128 * 1024:
            return rejected("Configuration must be smaller than 128 KB.")
        else:
            try:
                hostnames = site_hostnames(get_db(), site)
                validate_site_config(
                    config,
                    site["document_root"],
                    site["port"],
                    hostnames,
                    current_app.config["SITE_GATEWAY_PORT"] if hostnames else None,
                )
            except NginxConfigError as exc:
                return rejected(str(exc))

            database = get_db()
            database.execute(
                "UPDATE sites SET nginx_config = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (config, site_id),
            )
            runtime = current_app.extensions["runtime_manager"]
            if not runtime.nginx_binary:
                database.commit()
                flash(
                    "Configuration saved. Nginx is not installed, so syntax validation is unavailable.",
                    "warning",
                )
                return redirect(url_for("deployments.edit_config", site_id=site_id))

            valid, message = runtime.validate_nginx(activating_site_id=site_id)
            if not valid:
                database.rollback()
                runtime.sync_nginx_configs()
                return rejected(f"Configuration was not saved: {message}")

            database.commit()
            if site["status"] == "running" and site["runtime_backend"] == "nginx":
                try:
                    runtime.restart_site(site_id)
                except RuntimeErrorDetail as exc:
                    flash(f"Saved, but Nginx reload failed: {exc}", "warning")
                else:
                    flash("Configuration saved, validated, and reloaded.", "success")
            else:
                runtime.sync_nginx_configs()
                flash(message, "success")
            return redirect(url_for("deployments.edit_config", site_id=site_id))
    return render_template("config_editor.html", title=f"Edit {site['name']}", site=site)


@bp.post("/sites/<int:site_id>/delete")
@login_required
def delete_site(site_id):
    validate_csrf()
    site = owned_site(site_id, manage=True)
    if not can_delete_site(site):
        flash("Only the site's owner can delete it.", "error")
        return action_redirect("deployments.site_detail", site_id=site_id)
    try:
        current_app.extensions["runtime_manager"].stop_site(site_id)
    except RuntimeErrorDetail as exc:
        flash(f"Site was not deleted because it could not be stopped: {exc}", "error")
        return action_redirect("deployments.site_detail", site_id=site_id)
    if site["kind"] == "app":
        try:
            current_app.extensions["runtime_manager"].remove_app(
                site, delete_data=request.form.get("delete_data") == "on"
            )
        except app_support.AppError as exc:
            flash(f"The app's container could not be fully removed: {exc}", "warning")
    database = get_db()
    database.execute("DELETE FROM sites WHERE id = ?", (site_id,))
    database.commit()
    refresh_routing()
    flash(f"{site['name']} was deleted.", "success")
    return action_redirect("deployments.dashboard", view="apps" if site["kind"] == "app" else "sites")


@bp.post("/repositories/<int:repository_id>/delete")
@login_required
def delete_repository(repository_id):
    validate_csrf()
    repository = owned_repository(repository_id, manage=True)
    refresh_manager = current_app.extensions["repository_refresh_manager"]
    with refresh_manager.repository_lock(repository_id):
        database = get_db()
        sites = database.execute(
            "SELECT * FROM sites WHERE repository_id = ?",
            (repository_id,),
        ).fetchall()
        for site in sites:
            try:
                current_app.extensions["runtime_manager"].stop_site(site["id"])
            except RuntimeErrorDetail as exc:
                flash(
                    f"Repository was not deleted because one of its sites could not be stopped: {exc}",
                    "error",
                )
                return action_redirect("deployments.dashboard", view="sources")
        for site in sites:
            if site["kind"] == "app":
                try:
                    # Keep app data volumes; they can be removed by an admin.
                    current_app.extensions["runtime_manager"].remove_app(site, delete_data=False)
                except app_support.AppError:
                    pass
        database.execute(
            "DELETE FROM repositories WHERE id = ?",
            (repository_id,),
        )
        database.commit()
        refresh_routing()
        if repository["pending_path"]:
            pending = Path(repository["pending_path"])
            if repository_path_is_managed(pending):
                shutil.rmtree(pending, ignore_errors=True)
        if repository_path_is_managed(repository["local_path"]):
            shutil.rmtree(repository["local_path"], ignore_errors=True)
            flash(f"Repository {repository['name']} and its sites were deleted.", "success")
        else:
            flash(
                f"Repository record {repository['name']} was deleted, but its unsafe stored path was not removed.",
                "warning",
            )
    return action_redirect("deployments.dashboard", view="sources")
