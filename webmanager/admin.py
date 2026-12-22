import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import (
    send_file,
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from .access_control import (
    ACCESS_MANAGE,
    GROUPS_MANAGE,
    USERS_MANAGE,
    admin_access_required,
    delegable,
    has_permission,
    is_admin,
)
from .db import get_db, get_setting, set_setting
from .domains import (
    ACCESS_CHOICES,
    blocked_domain_names,
    dashboard_hostname,
    domain_is_dashboard,
    domain_is_blocked,
    normalize_domain,
    site_hostnames,
)
import secrets

from . import domains as domain_support
from . import activity, app_limits, backups, config_sync, failover, health, mesh, notifications, plans, quotas, server_aliases, server_control, settings_editor, settings_rollout, system_metrics
from .security import insecure_cookie_reasons, login_required, validate_csrf
from .version import VERSION
from .services import RuntimeErrorDetail
from .update_status import (
    auto_install_enabled,
    live_checks_enabled,
    read_update_status,
    request_program_update,
    request_program_update_check,
    run_live_check,
    set_auto_install,
    updater_active,
)


bp = Blueprint("admin", __name__, url_prefix="/admin")
GROUP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{1,59}$")
ACCESS_ROLES = {"", "viewer", "operator"}
PERMISSION_PROFILES = {
    "team": {
        "name": "Team only",
        "description": "No platform-wide access. Use pools to grant site access.",
        "permissions": set(),
    },
    "viewer": {
        "name": "All-site viewer",
        "description": "Can inspect every repository and site, but cannot change them.",
        "permissions": {"resources.view_all"},
    },
    "operator": {
        "name": "All-site manager",
        "description": "Can inspect and operate every repository and site.",
        "permissions": {"resources.view_all", "resources.manage_all"},
    },
    "app_host": {
        "name": "App hosts",
        "description": "No platform-wide access, but can deploy apps (containers) when app hosting is on.",
        "permissions": {"apps.host"},
    },
    "access_admin": {
        "name": "Access administrator",
        "description": "Can manage pools and grants without managing accounts.",
        "permissions": {"access.manage"},
    },
    "account_admin": {
        "name": "Account administrator",
        "description": "Can manage people and teams.",
        "permissions": {"users.manage", "groups.manage"},
    },
    "delegated_admin": {
        "name": "Delegated administrator",
        "description": "Can manage all sites, people, teams, pools, and grants.",
        "permissions": {
            "resources.view_all",
            "resources.manage_all",
            "users.manage",
            "groups.manage",
            "access.manage",
        },
    },
}


def _permission_codes(database):
    return {
        row["code"]
        for row in database.execute("SELECT code FROM permissions").fetchall()
    }


def _selected_permissions(database):
    profile = request.form.get("permission_profile", "").strip()
    if profile and profile != "custom":
        if profile not in PERMISSION_PROFILES:
            abort(400, "Unknown access profile.")
        selected = set(PERMISSION_PROFILES[profile]["permissions"])
    else:
        selected = set(request.form.getlist("permissions"))
    if not selected <= _permission_codes(database):
        abort(400, "Unknown permission.")
    if not is_admin() and not selected <= delegable():
        abort(403)
    return selected


def _permission_profile(permission_codes):
    codes = set(permission_codes)
    for key, profile in PERMISSION_PROFILES.items():
        if codes == profile["permissions"]:
            return key
    return "custom"


def _replace_acl(database, table, scope_column, scope_id, users, groups):
    grants = []
    for subject, rows in (("user", users), ("group", groups)):
        for row in rows:
            role = request.form.get(f"{subject}_role_{row['id']}", "")
            if role not in ACCESS_ROLES:
                abort(400, "Unknown access role.")
            if role:
                grants.append(
                    (
                        scope_id,
                        row["id"] if subject == "user" else None,
                        row["id"] if subject == "group" else None,
                        role,
                    )
                )
    database.execute(f"DELETE FROM {table} WHERE {scope_column} = ?", (scope_id,))
    database.executemany(
        f"""
        INSERT INTO {table} ({scope_column}, user_id, group_id, role)
        VALUES (?, ?, ?, ?)
        """,
        grants,
    )


@bp.get("/")
@login_required
@admin_access_required(USERS_MANAGE, GROUPS_MANAGE, ACCESS_MANAGE)
def dashboard():
    database = get_db()
    can_manage_users = has_permission(USERS_MANAGE)
    can_manage_groups = has_permission(GROUPS_MANAGE)
    can_manage_access = has_permission(ACCESS_MANAGE)
    super_admin = is_admin()
    available_sections = set()
    if can_manage_users:
        available_sections.add("people")
    if can_manage_groups:
        available_sections.add("teams")
    if super_admin:
        available_sections.add("updates")
        available_sections.add("plans")
    requested_section = request.args.get("section", "overview")
    active_section = {
        "users": "people",
        "groups": "teams",
    }.get(requested_section, requested_section)
    if active_section not in available_sections:
        # The old overview page is gone; land on the first section this
        # person can actually manage.
        for section in ("people", "teams"):
            if section in available_sections:
                return redirect(url_for("admin.dashboard", section=section))
        if can_manage_access:
            return redirect(url_for("admin.access_dashboard"))
        return redirect(url_for("admin.dashboard", section="updates"))
    users = database.execute(
        """
        SELECT users.*,
               GROUP_CONCAT(groups.name, ', ') AS group_names
        FROM users
        LEFT JOIN user_groups ON user_groups.user_id = users.id
        LEFT JOIN groups ON groups.id = user_groups.group_id
        GROUP BY users.id
        ORDER BY users.created_at, users.id
        """
    ).fetchall()
    groups = database.execute(
        """
        SELECT groups.*, COUNT(DISTINCT user_groups.user_id) AS member_count
        FROM groups
        LEFT JOIN user_groups ON user_groups.group_id = groups.id
        GROUP BY groups.id
        ORDER BY groups.name COLLATE NOCASE
        """
    ).fetchall()
    memberships = {
        row["user_id"]: set()
        for row in database.execute("SELECT id AS user_id FROM users").fetchall()
    }
    for row in database.execute("SELECT user_id, group_id FROM user_groups").fetchall():
        memberships.setdefault(row["user_id"], set()).add(row["group_id"])
    group_permissions = {group["id"]: set() for group in groups}
    for row in database.execute(
        "SELECT group_id, permission_code FROM group_permissions"
    ).fetchall():
        group_permissions.setdefault(row["group_id"], set()).add(
            row["permission_code"]
        )
    group_profiles = {
        group_id: _permission_profile(codes)
        for group_id, codes in group_permissions.items()
    }
    permissions = database.execute(
        "SELECT * FROM permissions ORDER BY name"
    ).fetchall()
    counts = {
        "users": len(users),
        "active_users": sum(bool(user["is_active"]) for user in users),
        "groups": len(groups),
        "pools": database.execute("SELECT COUNT(*) AS count FROM pools").fetchone()[
            "count"
        ],
        "sites": database.execute("SELECT COUNT(*) AS count FROM sites").fetchone()[
            "count"
        ],
        "domains": database.execute("SELECT COUNT(*) AS count FROM domains").fetchone()[
            "count"
        ],
    }
    quota_defaults = quotas.get_defaults(database)
    plan_list = plans.all_plans(database)
    default_plan = plans.default_plan_id(database)
    plan_names = {plan["id"]: plan["name"] for plan in plan_list}
    # What each person may have, after their plan and any custom limits.
    limits = {
        user["id"]: {kind: quotas.limit_for(database, user["id"], kind) for kind in quotas.KINDS}
        for user in users
    } if active_section == "people" else {}
    usage = {
        row["id"]: {"sites": row["site_count"], "sources": row["source_count"], "apps": row["app_count"]}
        for row in database.execute(
            """
            SELECT users.id,
                   (SELECT COUNT(*) FROM sites WHERE sites.user_id = users.id) AS site_count,
                   (SELECT COUNT(*) FROM sites WHERE sites.user_id = users.id AND sites.kind = 'app') AS app_count,
                   (SELECT COUNT(*) FROM repositories WHERE repositories.user_id = users.id) AS source_count
            FROM users
            """
        ).fetchall()
    }
    update_status = read_update_status() if super_admin else None
    update_auto_requested = False
    source_updates = None
    if active_section == "updates":
        update_auto_requested = _auto_request_program_check(update_status)
        source_updates = _source_update_summary(database)
    return render_template(
        "admin/dashboard.html",
        title="System" if active_section == "updates" else "People & access",
        user_hosts_apps=_who_hosts_apps(database, users, plan_list, default_plan) if active_section == "people" else {},
        plan_list=plan_list,
        default_plan=default_plan,
        plan_names=plan_names,
        limits=limits,
        active_section=active_section,
        counts=counts,
        users=users,
        groups=groups,
        memberships=memberships,
        group_permissions=group_permissions,
        group_profiles=group_profiles,
        permission_profiles=PERMISSION_PROFILES,
        permissions=permissions,
        can_manage_users=can_manage_users,
        can_manage_groups=can_manage_groups,
        can_manage_access=can_manage_access,
        super_admin=super_admin,
        update_status=update_status,
        # Super admins only: the version another server can be updated to.
        own_version=((update_status or {}).get("installed_commit") or "")[:12] or None,
        # Opened over https while apps are told http:// (PUBLIC_URL): their
        # links and sign-in addresses are wrong (Cloudflare Tunnel setups).
        public_scheme_mismatch=(
            active_section == "updates"
            and current_app.config["SITE_PUBLIC_SCHEME"] == "http"
            and dashboard_reached_over_https()
        ),
        webmanager_version=VERSION,
        settings_form=(
            {
                "settings": [
                    setting for setting in settings_editor.SETTINGS
                    if not setting["apps"] or current_app.config.get("APPS_ENABLED")
                ],
                "values": settings_editor.current_values(current_app.config),
                "status": server_control.read_status(),
                "blocked": server_control.settings_blocked_reason(),
                "replicas": _replicas_for_settings(),
                "rollout": settings_rollout.summary(current_app),
            }
            if active_section == "updates" and super_admin
            else None
        ),
        # Used over https while sign-in cookies aren't marked Secure.
        insecure_cookie_reasons=(
            insecure_cookie_reasons(current_app.config)
            + (["this page was opened over https"] if not current_app.config.get("SESSION_COOKIE_SECURE")
               and dashboard_reached_over_https() else [])
            if active_section == "updates"
            else []
        ),
        # Websites hosted next to the dashboard's own name, without the
        # sign-in cookie that only this exact host can set.
        cookie_neighbours=(
            domain_support.site_domains_next_to_dashboard(get_db(), [request.host.rsplit(":", 1)[0].strip("[]")])
            if active_section == "updates" and not current_app.config.get("SESSION_COOKIE_SECURE")
            else []
        ),
        app_control=(
            {
                "status": server_control.read_status(),
                "blocked": None if server_control.control_allowed() and server_control.control_active() is not False
                else server_control.blocked_reason(),
            }
            if active_section == "updates" and super_admin
            else None
        ),
        update_auto_requested=update_auto_requested,
        update_auto_install=(auto_install_enabled() if active_section == "updates" and super_admin else None),
        quota_defaults=quota_defaults,
        usage=usage,
        source_updates=source_updates,
        metrics=system_metrics.collect(current_app) if active_section == "updates" else None,
        app_hosting=(
            current_app.extensions["runtime_manager"].apps_status()
            if active_section == "updates"
            else None
        ),
        mesh_entries=(
            current_app.extensions["mesh_hub"].entries()
            if active_section == "updates"
            else None
        ),
        # Where to open each server: its replicaN.<dashboard domain> name when it has one.
        peer_links=(
            server_aliases.public_urls(database, server_aliases.request_scheme())
            if active_section == "updates"
            else {}
        ),
        # Every replica name and which server it belongs to.
        replica_names=(
            server_aliases.overview(
                database, current_app.extensions["mesh_hub"].roles(),
                {entry["url"]: entry["hostname"] for entry in current_app.extensions["mesh_hub"].entries()},
            )
            if active_section == "updates"
            else []
        ),
        backup_list=(backups.list_backups(current_app) if active_section == "updates" and super_admin else None),
        backup_keep=current_app.config.get("BACKUP_KEEP", 14),
        backups_enabled=bool(current_app.config.get("BACKUPS_ENABLED", True)),
        notify_url=(
            get_setting(database, notifications.SETTING, "")
            if active_section == "updates" and super_admin
            else None
        ),
        notify_public_url=(
            get_setting(database, notifications.PUBLIC_URL_SETTING, "")
            if active_section == "updates" and super_admin
            else None
        ),
        mesh_token_configured=bool(current_app.config.get("MESH_TOKEN")),
        mesh_token=(
            current_app.extensions["mesh_hub"].token
            if active_section == "updates" and super_admin
            else None
        ),
        # The address this admin is using is the best guess at how other
        # servers will reach this one (the page lets them change it).
        join_address=request.host_url.rstrip("/"),
        replication=(_replication_status() if active_section == "updates" else None),
        github_app=(_github_app_view(get_db()) if active_section == "updates" and super_admin else None),
        cloudflare_view=(_cloudflare_view(get_db()) if active_section == "updates" and super_admin else None),
        signin=(_signin_view(get_db()) if active_section == "updates" and super_admin else None),
        sync_status=(
            {"rows": config_sync.status_rows(current_app), "per_server": config_sync.PER_SERVER}
            if active_section == "updates" and super_admin else None
        ),
        updater_is_active=(updater_active() if active_section == "updates" else None),
        google_access_unrestricted=not (
            current_app.config["GOOGLE_ALLOWED_DOMAINS"]
            or current_app.config["GOOGLE_ALLOWED_EMAILS"]
        ),
    )


@bp.get("/domains")
@login_required
def domains_dashboard():
    if not is_admin():
        abort(403)
    from . import own_domains

    database = get_db()
    domain_rows = database.execute(
        """
        SELECT domains.*,
               owners.email AS owner_email, owners.username AS owner_username,
               COUNT(DISTINCT primary_sites.id)
               + COUNT(DISTINCT alias_sites.site_id) AS site_count
        FROM domains
        LEFT JOIN users AS owners ON owners.id = domains.owner_user_id
        LEFT JOIN sites AS primary_sites
          ON primary_sites.domain_id = domains.id
        LEFT JOIN site_domain_aliases AS alias_sites
          ON alias_sites.domain_id = domains.id
        GROUP BY domains.id
        ORDER BY domains.owner_user_id IS NOT NULL, domains.is_default DESC, domains.name COLLATE NOCASE
        """
    ).fetchall()
    blocked = blocked_domain_names(database)
    dashboard_domain_rows = database.execute(
        """
        SELECT * FROM dashboard_domains
        ORDER BY is_primary DESC, name COLLATE NOCASE
        """
    ).fetchall()
    from . import cloudflare

    cloudflare_on = cloudflare.enabled(database)
    chosen = {}
    for row in database.execute(
        """
        SELECT domain_access.domain_id, domain_access.group_id, groups.name AS group_name, users.email
        FROM domain_access
        LEFT JOIN groups ON groups.id = domain_access.group_id
        LEFT JOIN users ON users.id = domain_access.user_id
        ORDER BY groups.name COLLATE NOCASE, users.email COLLATE NOCASE
        """
    ):
        entry = chosen.setdefault(row["domain_id"], {"group_ids": set(), "group_names": [], "people": []})
        if row["group_id"] is not None:
            entry["group_ids"].add(row["group_id"])
            entry["group_names"].append(row["group_name"])
        elif row["email"]:
            entry["people"].append(row["email"])
    domains = [
        {
            **dict(domain),
            "is_blocked": domain_is_blocked(domain["name"], blocked),
            "is_dashboard": domain_is_dashboard(database, domain["name"]),
            "removal_warning": own_domains.removal_warning(database, domain["id"])
            if domain["owner_user_id"] is not None else "",
            "chosen_group_ids": chosen.get(domain["id"], {}).get("group_ids", set()),
            "chosen_group_names": chosen.get(domain["id"], {}).get("group_names", []),
            "chosen_people": chosen.get(domain["id"], {}).get("people", []),
            "routes": cloudflare.routes_for_domain(database, domain["id"]) if cloudflare_on else [],
            "zone": cloudflare.domain_zone(database, domain["name"]) if cloudflare_on else None,
        }
        for domain in domain_rows
    ]
    return render_template(
        "admin/domains.html",
        title="Domains",
        active_section="domains",
        domains=domains,
        access_choices=ACCESS_CHOICES,
        cloudflare_on=cloudflare_on,
        cloudflare_service=cloudflare.settings(database)["service"] if cloudflare_on else "http://localhost:8080",
        groups=database.execute("SELECT id, name FROM groups ORDER BY name COLLATE NOCASE").fetchall(),
        dashboard_domains=dashboard_domain_rows,
        dashboard_domain_draft=session.pop("dashboard_domain_draft", None) or {},
        domain_draft=session.pop("domain_draft", None) or {},
        blocked_domains=sorted(blocked),
        dashboard_host=dashboard_hostname(),
        can_manage_users=has_permission(USERS_MANAGE),
        can_manage_groups=has_permission(GROUPS_MANAGE),
        can_manage_access=has_permission(ACCESS_MANAGE),
        super_admin=True,
    )


def _keep_typed_domain(form_key):
    """Remember what was typed in an Add domain form, so the page shows it again after an error.

    Kept in the session for the next page view only (domains_dashboard pops it).
    """
    session[form_key] = {
        "name": request.form.get("name", "")[:253],
        "checked": request.form.get("is_primary" if form_key == "dashboard_domain_draft" else "is_default") == "on",
    }


def _apply_dashboard_domain_change(database, success_message):
    try:
        current_app.extensions["runtime_manager"].apply_nginx_configs()
    except RuntimeErrorDetail as exc:
        database.rollback()
        try:
            current_app.extensions["runtime_manager"].apply_nginx_configs()
        except RuntimeErrorDetail:
            pass
        flash(f"Dashboard domain change was not applied: {exc}", "error")
    else:
        database.commit()
        flash(success_message, "success")
    return redirect(url_for("admin.domains_dashboard"))


@bp.post("/domains/dashboard")
@login_required
def create_dashboard_domain():
    validate_csrf()
    if not is_admin():
        abort(403)
    try:
        name = normalize_domain(request.form.get("name", ""))
    except ValueError as exc:
        flash(str(exc), "error")
        _keep_typed_domain("dashboard_domain_draft")
        return redirect(url_for("admin.domains_dashboard"))
    database = get_db()
    assigned_hostnames = {
        hostname
        for site in database.execute("SELECT * FROM sites").fetchall()
        for hostname in site_hostnames(database, site)
    }
    if name in assigned_hostnames:
        flash("That hostname is already assigned to a hosted site.", "error")
        _keep_typed_domain("dashboard_domain_draft")
        return redirect(url_for("admin.domains_dashboard"))
    make_primary = request.form.get("is_primary") == "on"
    has_primary = database.execute(
        "SELECT 1 FROM dashboard_domains WHERE is_primary = 1"
    ).fetchone()
    if make_primary or has_primary is None:
        database.execute("UPDATE dashboard_domains SET is_primary = 0")
        make_primary = True
    try:
        database.execute(
            "INSERT INTO dashboard_domains (name, is_primary) VALUES (?, ?)",
            (name, int(make_primary)),
        )
    except sqlite3.IntegrityError:
        database.rollback()
        flash("That dashboard domain already exists.", "error")
        _keep_typed_domain("dashboard_domain_draft")
        return redirect(url_for("admin.domains_dashboard"))
    return _apply_dashboard_domain_change(
        database,
        f"Dashboard domain {name} added.",
    )


@bp.post("/domains/dashboard/<int:domain_id>/primary")
@login_required
def set_primary_dashboard_domain(domain_id):
    validate_csrf()
    if not is_admin():
        abort(403)
    database = get_db()
    domain = database.execute(
        "SELECT * FROM dashboard_domains WHERE id = ?",
        (domain_id,),
    ).fetchone()
    if domain is None:
        abort(404)
    database.execute("UPDATE dashboard_domains SET is_primary = 0")
    database.execute(
        "UPDATE dashboard_domains SET is_primary = 1 WHERE id = ?",
        (domain_id,),
    )
    return _apply_dashboard_domain_change(
        database,
        f"{domain['name']} is now the primary dashboard domain.",
    )


@bp.post("/domains/dashboard/<int:domain_id>/delete")
@login_required
def delete_dashboard_domain(domain_id):
    validate_csrf()
    if not is_admin():
        abort(403)
    database = get_db()
    domain = database.execute(
        "SELECT * FROM dashboard_domains WHERE id = ?",
        (domain_id,),
    ).fetchone()
    if domain is None:
        abort(404)
    count = database.execute(
        "SELECT COUNT(*) AS count FROM dashboard_domains"
    ).fetchone()["count"]
    if count <= 1:
        flash("At least one dashboard domain must remain configured.", "error")
        return redirect(url_for("admin.domains_dashboard"))
    if domain["is_primary"]:
        flash("Make another dashboard domain primary before deleting this one.", "error")
        return redirect(url_for("admin.domains_dashboard"))
    database.execute("DELETE FROM dashboard_domains WHERE id = ?", (domain_id,))
    return _apply_dashboard_domain_change(
        database,
        f"Dashboard domain {domain['name']} removed.",
    )


@bp.post("/domains")
@login_required
def create_domain():
    validate_csrf()
    if not is_admin():
        abort(403)
    try:
        name = normalize_domain(request.form.get("name", ""))
    except ValueError as exc:
        flash(str(exc), "error")
        _keep_typed_domain("domain_draft")
        return redirect(url_for("admin.domains_dashboard"))
    database = get_db()
    from . import own_domains

    if own_domains.prune_unverified(database):
        database.commit()
    blocked = blocked_domain_names(database)
    if domain_is_blocked(name, blocked):
        flash(
            f"{name} is blocked by the deployment-domain blocklist.",
            "error",
        )
        _keep_typed_domain("domain_draft")
        return redirect(url_for("admin.domains_dashboard"))
    make_default = request.form.get("is_default") == "on"
    try:
        has_domains = database.execute("SELECT 1 FROM domains LIMIT 1").fetchone()
        current_default = database.execute(
            "SELECT name FROM domains WHERE is_default = 1"
        ).fetchone()
        should_make_default = make_default or has_domains is None
        if current_default and domain_is_blocked(current_default["name"], blocked):
            should_make_default = True
        if should_make_default:
            database.execute("UPDATE domains SET is_default = 0")
            make_default = True
        database.execute(
            "INSERT INTO domains (name, is_default) VALUES (?, ?)",
            (name, int(make_default)),
        )
        database.commit()
    except sqlite3.IntegrityError:
        database.rollback()
        flash("That domain already exists.", "error")
        _keep_typed_domain("domain_draft")
    else:
        flash(f"Domain {name} added.", "success")
    return redirect(url_for("admin.domains_dashboard"))


@bp.post("/domains/<int:domain_id>/default")
@login_required
def set_default_domain(domain_id):
    validate_csrf()
    if not is_admin():
        abort(403)
    database = get_db()
    domain = database.execute(
        "SELECT * FROM domains WHERE id = ?",
        (domain_id,),
    ).fetchone()
    if domain is None:
        abort(404)
    if domain_is_blocked(domain["name"], blocked_domain_names(database)):
        flash("A blocked domain cannot be the default.", "error")
        return redirect(url_for("admin.domains_dashboard"))
    if domain["owner_user_id"] is not None:
        flash("A domain someone added to their own account can't be the default.", "error")
        return redirect(url_for("admin.domains_dashboard"))
    if (domain["access"] or "everyone") != "everyone":
        flash(f"{domain['name']} isn't open to everyone, so it can't be the default: everyone's sites fall back "
              "to the default domain. Set its access to Everyone first.", "error")
        return redirect(url_for("admin.domains_dashboard"))
    database.execute("UPDATE domains SET is_default = 0")
    database.execute(
        "UPDATE domains SET is_default = 1 WHERE id = ?",
        (domain_id,),
    )
    database.commit()
    flash(f"{domain['name']} is now the default deployment domain.", "success")
    return redirect(url_for("admin.domains_dashboard"))


@bp.post("/domains/<int:domain_id>/access")
@login_required
def domain_access(domain_id):
    """Super admins: who may use a shared domain (everyone, super admins
    only, or chosen administrators' teams and people)."""
    validate_csrf()
    if not is_admin():
        abort(403)
    database = get_db()
    domain = database.execute("SELECT * FROM domains WHERE id = ?", (domain_id,)).fetchone()
    if domain is None or domain["owner_user_id"] is not None:
        abort(404)
    back = redirect(url_for("admin.domains_dashboard") + f"#access-{domain_id}")
    access = request.form.get("access", "")
    if access not in ACCESS_CHOICES:
        flash("Choose who can use the domain.", "error")
        return back
    if domain["is_default"] and access != "everyone":
        flash(f"{domain['name']} is the default domain, so it stays open to everyone: sites fall back to it. "
              "Make another domain the default first.", "error")
        return back
    group_ids, user_ids, people = [], [], []
    if access == "chosen":
        known_groups = {row["id"] for row in database.execute("SELECT id FROM groups")}
        for raw in request.form.getlist("group_ids"):
            if not raw.isdigit() or int(raw) not in known_groups:
                flash("Only administrators' teams can be chosen.", "error")
                return back
            group_ids.append(int(raw))
        for email in re.split(r"[\s,;]+", request.form.get("people", "")):
            if not email:
                continue
            person = database.execute("SELECT id, email FROM users WHERE email = ? COLLATE NOCASE",
                                      (email,)).fetchone()
            if person is None:
                flash(f"No account has the email {email}. They must have signed in once.", "error")
                return back
            user_ids.append(person["id"])
            people.append(person["email"])
    database.execute("UPDATE domains SET access = ? WHERE id = ?", (access, domain_id))
    database.execute("DELETE FROM domain_access WHERE domain_id = ?", (domain_id,))
    database.executemany("INSERT INTO domain_access (domain_id, group_id) VALUES (?, ?)",
                         [(domain_id, group_id) for group_id in dict.fromkeys(group_ids)])
    database.executemany("INSERT INTO domain_access (domain_id, user_id) VALUES (?, ?)",
                         [(domain_id, user_id) for user_id in dict.fromkeys(user_ids)])
    database.commit()
    detail = ACCESS_CHOICES[access]
    if access == "chosen":
        names = [row["name"] for row in database.execute(
            f"SELECT name FROM groups WHERE id IN ({','.join('?' for _ in group_ids)}) ORDER BY name",
            tuple(group_ids))] if group_ids else []
        detail += ": " + (", ".join([f"{name} (admin team)" for name in names] + people) or "nobody yet")
    flash(f"Who can use {domain['name']}: {detail}. Sites already on it keep working.", "success")
    return back


@bp.post("/domains/default/reset")
@login_required
def reset_default_domain():
    validate_csrf()
    if not is_admin():
        abort(403)
    database = get_db()
    previous = database.execute(
        "SELECT name FROM domains WHERE is_default = 1"
    ).fetchone()
    database.execute("UPDATE domains SET is_default = 0")
    database.execute(
        """
        INSERT OR REPLACE INTO app_settings (key, value)
        VALUES ('domain_defaults_initialized', '1')
        """
    )
    database.commit()
    if previous:
        flash(
            f"Default deployment domain cleared. {previous['name']} remains available.",
            "success",
        )
    else:
        flash("No default deployment domain is currently set.", "warning")
    return redirect(url_for("admin.domains_dashboard"))


@bp.post("/domains/<int:domain_id>/delete")
@login_required
def delete_domain(domain_id):
    validate_csrf()
    if not is_admin():
        abort(403)
    database = get_db()
    domain = database.execute(
        """
        SELECT domains.*,
               COUNT(DISTINCT primary_sites.id)
               + COUNT(DISTINCT alias_sites.site_id) AS site_count
        FROM domains
        LEFT JOIN sites AS primary_sites
          ON primary_sites.domain_id = domains.id
        LEFT JOIN site_domain_aliases AS alias_sites
          ON alias_sites.domain_id = domains.id
        WHERE domains.id = ?
        GROUP BY domains.id
        """,
        (domain_id,),
    ).fetchone()
    if domain is None:
        abort(404)
    if domain["owner_user_id"] is not None:
        from . import own_domains

        outcomes = own_domains.release(database, domain_id, current_app.extensions.get("runtime_manager"))
        moved = own_domains.summary_outcomes(outcomes)
        flash(f"Domain {domain['name']} removed." + (f" {moved}." if moved else ""), "success")
        return redirect(url_for("admin.domains_dashboard"))
    if domain["site_count"]:
        flash(
            f"Move the {domain['site_count']} assigned site(s) before deleting this domain.",
            "error",
        )
        return redirect(url_for("admin.domains_dashboard"))
    database.execute("DELETE FROM domains WHERE id = ?", (domain_id,))
    if domain["is_default"]:
        blocked = blocked_domain_names(database)
        replacement = next(
            (
                row
                for row in database.execute(
                    "SELECT id, name FROM domains WHERE owner_user_id IS NULL ORDER BY id"
                ).fetchall()
                if not domain_is_blocked(row["name"], blocked)
            ),
            None,
        )
        if replacement:
            database.execute(
                "UPDATE domains SET is_default = 1 WHERE id = ?",
                (replacement["id"],),
            )
    database.commit()
    flash(f"Domain {domain['name']} removed.", "success")
    return redirect(url_for("admin.domains_dashboard"))


@bp.post("/domains/blocklist")
@login_required
def update_domain_blocklist():
    validate_csrf()
    if not is_admin():
        abort(403)
    raw_entries = re.split(r"[\s,]+", request.form.get("blocked_domains", ""))
    try:
        blocked = {
            normalize_domain(value)
            for value in raw_entries
            if value.strip()
        }
    except ValueError as exc:
        flash(f"Blocklist not saved: {exc}", "error")
        return redirect(url_for("admin.domains_dashboard"))

    database = get_db()
    database.execute("DELETE FROM blocked_domains")
    database.executemany(
        "INSERT INTO blocked_domains (name) VALUES (?)",
        ((name,) for name in sorted(blocked)),
    )
    default = database.execute(
        "SELECT id, name FROM domains WHERE is_default = 1"
    ).fetchone()
    if default and domain_is_blocked(default["name"], blocked):
        database.execute("UPDATE domains SET is_default = 0")
        replacement = next(
            (
                row
                for row in database.execute(
                    "SELECT id, name FROM domains WHERE owner_user_id IS NULL ORDER BY id"
                ).fetchall()
                if not domain_is_blocked(row["name"], blocked)
            ),
            None,
        )
        if replacement:
            database.execute(
                "UPDATE domains SET is_default = 1 WHERE id = ?",
                (replacement["id"],),
            )
    database.commit()
    flash(
        f"Domain blocklist saved with {len(blocked)} entr{'y' if len(blocked) == 1 else 'ies'}.",
        "success",
    )
    return redirect(url_for("admin.domains_dashboard"))


@bp.get("/access")
@login_required
@admin_access_required(ACCESS_MANAGE)
def access_dashboard():
    database = get_db()
    active_section = request.args.get("section", "pools")
    if active_section not in {"pools", "sites"}:
        active_section = "pools"
    users = database.execute(
        """
        SELECT id, username, email, display_name, is_active
        FROM users
        ORDER BY COALESCE(display_name, email, username) COLLATE NOCASE
        """
    ).fetchall()
    groups = database.execute(
        "SELECT id, name FROM groups ORDER BY name COLLATE NOCASE"
    ).fetchall()
    pools = database.execute(
        """
        SELECT pools.*, COUNT(pool_sites.site_id) AS site_count
        FROM pools
        LEFT JOIN pool_sites ON pool_sites.pool_id = pools.id
        GROUP BY pools.id
        ORDER BY pools.name COLLATE NOCASE
        """
    ).fetchall()
    sites = database.execute(
        """
        SELECT sites.id, sites.name, sites.slug,
               users.display_name AS owner_name, users.email AS owner_email,
               pools.id AS pool_id, pools.name AS pool_name
        FROM sites
        JOIN users ON users.id = sites.user_id
        LEFT JOIN pool_sites ON pool_sites.site_id = sites.id
        LEFT JOIN pools ON pools.id = pool_sites.pool_id
        ORDER BY sites.name COLLATE NOCASE
        """
    ).fetchall()
    pool_acl = {
        (row["pool_id"], "user" if row["user_id"] is not None else "group",
         row["user_id"] if row["user_id"] is not None else row["group_id"]): row["role"]
        for row in database.execute("SELECT * FROM pool_acl").fetchall()
    }
    site_acl = {
        (row["site_id"], "user" if row["user_id"] is not None else "group",
         row["user_id"] if row["user_id"] is not None else row["group_id"]): row["role"]
        for row in database.execute("SELECT * FROM site_acl").fetchall()
    }
    return render_template(
        "admin/access.html",
        title="People & access",
        active_section=active_section,
        users=users,
        groups=groups,
        pools=pools,
        sites=sites,
        pool_acl=pool_acl,
        site_acl=site_acl,
        can_manage_users=has_permission(USERS_MANAGE),
        can_manage_groups=has_permission(GROUPS_MANAGE),
        can_manage_access=True,
        super_admin=is_admin(),
    )


@bp.post("/pools")
@login_required
@admin_access_required(ACCESS_MANAGE)
def create_pool():
    validate_csrf()
    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    if not GROUP_NAME_RE.fullmatch(name):
        flash("Pool names must be 2-60 letters, numbers, spaces, dots, dashes, or underscores.", "error")
        return redirect(url_for("admin.access_dashboard", section="pools"))
    try:
        database = get_db()
        database.execute(
            "INSERT INTO pools (name, description) VALUES (?, ?)",
            (name, description[:300] or None),
        )
        database.commit()
    except sqlite3.IntegrityError:
        database.rollback()
        flash("A pool with that name already exists.", "error")
    else:
        flash(f"Pool {name} created.", "success")
    return redirect(url_for("admin.access_dashboard", section="pools"))


@bp.post("/pools/<int:pool_id>")
@login_required
@admin_access_required(ACCESS_MANAGE)
def update_pool(pool_id):
    validate_csrf()
    database = get_db()
    pool = database.execute("SELECT * FROM pools WHERE id = ?", (pool_id,)).fetchone()
    if pool is None:
        abort(404)
    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    if not GROUP_NAME_RE.fullmatch(name):
        flash("Enter a valid pool name.", "error")
        return redirect(url_for("admin.access_dashboard", section="pools"))
    users = database.execute("SELECT id FROM users").fetchall()
    groups = database.execute("SELECT id FROM groups").fetchall()
    valid_site_ids = {
        row["id"] for row in database.execute("SELECT id FROM sites").fetchall()
    }
    site_ids = {
        int(value) for value in request.form.getlist("sites") if value.isdigit()
    }
    if not site_ids <= valid_site_ids:
        abort(400, "Unknown site.")
    try:
        database.execute(
            """
            UPDATE pools
            SET name = ?, description = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (name, description[:300] or None, pool_id),
        )
        database.execute("DELETE FROM pool_sites WHERE pool_id = ?", (pool_id,))
        if site_ids:
            placeholders = ",".join("?" for _ in site_ids)
            database.execute(
                f"DELETE FROM pool_sites WHERE site_id IN ({placeholders})",
                tuple(sorted(site_ids)),
            )
            database.executemany(
                "INSERT INTO pool_sites (pool_id, site_id) VALUES (?, ?)",
                ((pool_id, site_id) for site_id in sorted(site_ids)),
            )
        _replace_acl(database, "pool_acl", "pool_id", pool_id, users, groups)
        database.commit()
    except sqlite3.IntegrityError:
        database.rollback()
        flash("That pool name or assignment conflicts with an existing pool.", "error")
    else:
        flash(f"Pool {name} updated.", "success")
    return redirect(url_for("admin.access_dashboard", section="pools"))


@bp.post("/pools/<int:pool_id>/delete")
@login_required
@admin_access_required(ACCESS_MANAGE)
def delete_pool(pool_id):
    validate_csrf()
    database = get_db()
    pool = database.execute("SELECT * FROM pools WHERE id = ?", (pool_id,)).fetchone()
    if pool is None:
        abort(404)
    database.execute("DELETE FROM pools WHERE id = ?", (pool_id,))
    database.commit()
    flash(f"Pool {pool['name']} deleted. Its sites were not deleted.", "success")
    return redirect(url_for("admin.access_dashboard", section="pools"))


@bp.post("/sites/<int:site_id>/access")
@login_required
@admin_access_required(ACCESS_MANAGE)
def update_site_access(site_id):
    validate_csrf()
    database = get_db()
    site = database.execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
    if site is None:
        abort(404)
    users = database.execute("SELECT id FROM users").fetchall()
    groups = database.execute("SELECT id FROM groups").fetchall()
    _replace_acl(database, "site_acl", "site_id", site_id, users, groups)
    database.commit()
    flash(f"Direct access for {site['name']} updated.", "success")
    return redirect(url_for("admin.access_dashboard", section="sites"))


@bp.post("/updates/install")
@login_required
def install_program_update():
    validate_csrf()
    if not is_admin():
        abort(403)

    status = read_update_status()
    commit = request.form.get("commit", "").strip()
    if (
        not status["update_available"]
        or status["available_commit"] != commit
        # "error" is a version that failed to install: approving it again retries it.
        or status["state"] not in {"available", "error"}
    ):
        flash("That update is no longer available. Wait for the next check.", "error")
        return redirect(url_for("admin.dashboard", section="updates") + "#updates")

    if updater_active() is False:
        flash(
            "This update can't be installed from here because the updater service is "
            "switched off on this server. On the server, run: sudo systemctl enable --now "
            "webmanager-update.path webmanager-update.timer (or re-run setup.sh), then approve again.",
            "error",
        )
        return redirect(url_for("admin.dashboard", section="updates") + "#updates")

    try:
        request_program_update(commit)
    except (OSError, ValueError) as exc:
        flash(f"Could not request the update: {exc}", "error")
    else:
        flash(
            "Update approved. WebManager will test, back up all data, and install it.",
            "success",
        )
    return redirect(url_for("admin.dashboard", section="updates") + "#updates")


@bp.post("/servers/sharing")
@login_required
def enable_server_sharing():
    """Give this server a shared token so other servers can join it, without
    anyone editing a settings file or restarting anything."""
    validate_csrf()
    if not is_admin():
        abort(403)
    hub = current_app.extensions["mesh_hub"]
    if hub.token:
        flash("Server sharing is already on.", "success")
        return redirect(url_for("admin.dashboard", section="updates") + "#servers")
    token = secrets.token_hex(24)
    try:
        mesh.save_token(current_app, token)
    except OSError as exc:
        flash(f"Could not save the sharing token: {exc}", "error")
        return redirect(url_for("admin.dashboard", section="updates") + "#servers")
    current_app.config["MESH_TOKEN"] = token
    hub.set_token(token)
    flash("Server sharing is on. Copy the command below onto the new server.", "success")
    return redirect(url_for("admin.dashboard", section="updates") + "#servers")


@bp.post("/servers/add")
@login_required
def add_server():
    validate_csrf()
    if not is_admin():
        abort(403)
    back = url_for("admin.dashboard", section="updates") + "#servers"
    url = mesh.normalize_peer_url(request.form.get("url", ""))
    if url is None:
        flash("Enter the other server's address, for example http://192.168.1.21:8080.", "error")
        return redirect(back)
    hub = current_app.extensions["mesh_hub"]
    if not hub.token:
        flash("Turn on server sharing first, so both servers have a token.", "error")
        return redirect(back)
    ok, error, hint = hub.probe(url)
    hub.add_saved_url(url)
    if ok:
        flash(f"{url} added.", "success")
    else:
        flash(
            f"{url} was added, but it isn't answering yet: {error} {hint or ''}".strip(),
            "error",
        )
    return redirect(back)


@bp.post("/servers/update")
@login_required
def update_server():
    """Bring another server in the group to the WebManager version this one
    runs (typically: update the primary, then press Update on each replica)."""
    validate_csrf()
    if not is_admin():
        abort(403)
    back = url_for("admin.dashboard", section="updates") + "#servers"
    hub = current_app.extensions["mesh_hub"]
    url = mesh.normalize_peer_url(request.form.get("url", ""))
    if url is None or url not in hub.urls:
        flash("That server is not in this server's list.", "error")
        return redirect(back)
    if not hub.token:
        flash("Turn on server sharing first, so the servers can talk to each other.", "error")
        return redirect(back)
    commit = read_update_status().get("installed_commit")
    if not commit:
        flash(
            "This server doesn't know which WebManager version it runs, so there is nothing to "
            "match. Install an update here first, then try again.",
            "error",
        )
        return redirect(back)
    ok, message = hub.request_update(url, commit)
    if ok:
        flash(f"Updating {url} to {commit[:12]}. {message}".strip(), "success")
    else:
        flash(f"Could not update {url}: {message}", "error")
    return redirect(back)


CONTROL_LABELS = {
    "apps_on": "turn app hosting on",
    "apps_off": "turn app hosting off",
    "auto_updates_on": "install WebManager updates by itself",
    "auto_updates_off": "wait for approval before installing updates",
    "sync_now": "sync now",
}


@bp.post("/servers/control")
@login_required
def control_server():
    """Change a setting of another server in the group from this one's list."""
    validate_csrf()
    if not is_admin():
        abort(403)
    back = url_for("admin.dashboard", section="updates") + "#servers"
    hub = current_app.extensions["mesh_hub"]
    url = mesh.normalize_peer_url(request.form.get("url", ""))
    action = request.form.get("action", "")
    if url is None or url not in hub.urls:
        flash("That server is not in this server's list.", "error")
        return redirect(back)
    if action not in mesh.CONTROL_ACTIONS:
        flash("Unknown change.", "error")
        return redirect(back)
    if not hub.token:
        flash("Turn on server sharing first, so the servers can talk to each other.", "error")
        return redirect(back)
    ok, message = hub.control(url, action)
    if ok:
        flash(f"{url}: {message}", "success")
    else:
        flash(f"Could not {CONTROL_LABELS[action]} on {url}: {message}", "error")
    return redirect(back)


@bp.post("/apps/hosting")
@login_required
def set_app_hosting():
    """Turn app hosting on or off on this server (a root helper does it)."""
    validate_csrf()
    if not is_admin():
        abort(403)
    back = url_for("admin.dashboard", section="updates") + "#apps"
    enable = request.form.get("enabled") == "1"
    if bool(current_app.config.get("APPS_ENABLED")) == enable:
        flash(f"App hosting is already {'on' if enable else 'off'}.", "success")
        return redirect(back)
    reason = server_control.blocked_reason()
    if reason:
        flash(reason, "error")
        return redirect(back)
    try:
        server_control.request_app_hosting(enable)
    except OSError as exc:
        flash(f"Could not file the request: {exc}", "error")
        return redirect(back)
    flash(
        "Turning app hosting on: Docker is installed if needed, then WebManager restarts "
        "(a minute or two). This page shows when it's done."
        if enable
        else "Turning app hosting off: WebManager restarts in a moment. Apps that are running keep "
        "running until you stop them.",
        "success",
    )
    return redirect(back)


@bp.post("/settings")
@login_required
def save_settings():
    """Save the settings in settings_editor.SETTINGS to this server's settings
    file (a root helper does it, then restarts WebManager)."""
    validate_csrf()
    if not is_admin():
        abort(403)
    back = redirect(url_for("admin.dashboard", section="updates") + "#settings")
    reason = server_control.settings_blocked_reason()
    if reason:
        flash(reason, "error")
        return back
    current = settings_editor.current_values(current_app.config)
    changes = {}
    try:
        for setting in settings_editor.SETTINGS:
            key = setting["key"]
            if setting["kind"] == "flag":
                raw = "1" if request.form.get(key) == "1" else "0"
            elif key in request.form:
                raw = request.form.get(key)
            else:
                continue
            value = settings_editor.normalize(key, raw)
            if value != current.get(key):
                changes[key] = value
    except ValueError as exc:
        flash(str(exc), "error")
        return back
    if not changes:
        flash("Nothing changed.", "success")
        return back
    lockout = _signs_out_yourself(changes)
    if lockout:
        flash(lockout, "error")
        return back
    replicas = _replicas_for_settings()
    also_replicas = bool(replicas) and request.form.get("also_replicas") == "1"
    own_status = server_control.read_status()
    try:
        server_control.request_settings(changes)
        if also_replicas:
            settings_rollout.start(current_app, changes, replicas, own_status)
    except OSError as exc:
        flash(f"Could not file the request: {exc}", "error")
        return back
    names = ", ".join(settings_editor.BY_KEY[key]["label"] for key in changes)
    flash(
        f"Saving {names}. WebManager restarts in a moment; this page shows when it's done."
        + (f" Then the {len(replicas)} other server{'' if len(replicas) == 1 else 's'} get the same change, "
           "one at a time." if also_replicas else ""),
        "success",
    )
    return back


def _replicas_for_settings() -> list[str]:
    """The replicas a primary can send its settings to, in replicaN order."""
    manager = current_app.extensions.get("replication_manager")
    hub = current_app.extensions.get("mesh_hub")
    if hub is None or not hub.token or (manager is not None and manager.is_replica):
        return []
    return settings_rollout.replicas_in_order(current_app, hub)


def _signs_out_yourself(changes) -> str | None:
    """Refuse allow lists that leave out the super admin making the change."""
    emails = changes.get("WEBMANAGER_GOOGLE_ALLOWED_EMAILS", current_app.config["GOOGLE_ALLOWED_EMAILS"])
    domains = changes.get("WEBMANAGER_GOOGLE_ALLOWED_DOMAINS", current_app.config["GOOGLE_ALLOWED_DOMAINS"])
    emails = {item.strip().lower() for item in emails.split(",") if item.strip()}
    domains = {item.strip().lower() for item in domains.split(",") if item.strip()}
    if not emails and not domains:
        return None
    mine = (g.user["email"] or "").lower()
    if mine in emails or mine.rpartition("@")[2] in domains:
        return None
    return (
        f"Your own account ({mine or 'no email'}) isn't in the allowed emails or domains, so you couldn't "
        "sign in again. Add it to the list."
    )


@bp.post("/failover/acknowledge")
@login_required
def acknowledge_failover():
    """Hide the "failed over" warning once someone has checked things."""
    validate_csrf()
    if not is_admin():
        abort(403)
    try:
        failover.acknowledge(current_app, g.user["display_name"] or g.user["email"] or g.user["username"])
    except OSError as exc:
        flash(f"Could not save that: {exc}", "error")
    else:
        flash("Thanks. The failover warning is hidden; it comes back if this server takes over again.", "success")
    return redirect(request.referrer if _same_site(request.referrer) else url_for("deployments.dashboard"))


def dashboard_reached_over_https() -> bool:
    """Whether the browser reached this page over https, as told by a trusted
    proxy (X-Forwarded-Proto, believed only with WEBMANAGER_TRUST_PROXY on)
    or by Cloudflare (Cf-Visitor: {"scheme": "https"})."""
    if current_app.config.get("TRUST_PROXY") and request.scheme == "https":
        return True
    try:
        visitor = json.loads(request.headers.get("Cf-Visitor") or "{}")
    except ValueError:
        return False
    return isinstance(visitor, dict) and visitor.get("scheme") == "https"


def _same_site(address) -> bool:
    from urllib.parse import urlsplit

    if not address:
        return False
    parts = urlsplit(address)
    return parts.netloc == request.host and parts.scheme in ("http", "https")


@bp.post("/servers/remove")
@login_required
def remove_server():
    validate_csrf()
    if not is_admin():
        abort(403)
    url = mesh.normalize_peer_url(request.form.get("url", ""))
    if url and current_app.extensions["mesh_hub"].remove_saved_url(url):
        current_app.extensions["mesh_hub"]._named.discard(url)
        if server_aliases.remove(get_db(), url):
            runtime = current_app.extensions["runtime_manager"]
            if runtime.nginx_binary:
                try:
                    runtime.apply_nginx_configs()
                except RuntimeErrorDetail:
                    pass
        flash(f"{url} removed from this list.", "success")
    else:
        flash("That server is listed in the settings file, so remove it there.", "error")
    return redirect(url_for("admin.dashboard", section="updates") + "#servers")


@bp.post("/updates/auto")
@login_required
def set_program_auto_install():
    """Switch installing new WebManager versions by themselves on or off.

    The switch is a file the root updater looks for; it still runs the tests,
    takes the backup and rolls back exactly as it does for a manual approval."""
    validate_csrf()
    if not is_admin():
        abort(403)
    enable = request.form.get("enabled") == "1"
    if enable and updater_active() is False:
        flash(
            "The updater service is switched off on this server, so it can't install anything "
            "by itself yet. On the server run: sudo systemctl enable --now "
            "webmanager-update.path webmanager-update.timer (or re-run setup.sh), then try again.",
            "error",
        )
        return redirect(url_for("admin.dashboard", section="updates") + "#updates")
    try:
        set_auto_install(enable)
    except OSError as exc:
        flash(f"Could not change the setting: {exc}", "error")
        return redirect(url_for("admin.dashboard", section="updates") + "#updates")
    if enable:
        # Let the updater look now, so an update that is already waiting goes in.
        try:
            request_program_update_check()
        except OSError:
            pass
        flash(
            "Automatic installation is on. New versions are tested, backed up and installed by "
            "themselves; a failing one is rolled back and reported here.",
            "success",
        )
    else:
        flash("Automatic installation is off. New versions wait for your approval.", "success")
    return redirect(url_for("admin.dashboard", section="updates") + "#updates")


AUTO_CHECK_AFTER = timedelta(hours=1)
AUTO_RETRY_AFTER = timedelta(minutes=5)


def _auto_request_program_check(status):
    """Get a fresh update check going when the last one is stale.

    Opening the System page should never show hours-old update information.
    WebManager asks GitHub itself in the background (so it works even when
    the root updater service is off) and also leaves a request for the
    updater when that is running. Returns True when a check is under way.
    """
    if status is None or status.get("state") in {"testing", "backing_up", "installing"}:
        return False
    checked_at = status.get("checked_at")
    limit = AUTO_RETRY_AFTER if status.get("state") == "error" else AUTO_CHECK_AFTER
    stale = True
    if checked_at:
        try:
            moment = datetime.fromisoformat(
                str(checked_at).removesuffix(" UTC").replace("Z", "+00:00")
            )
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            stale = datetime.now(timezone.utc) - moment > limit
        except ValueError:
            stale = True
    if not stale:
        return False
    started = False
    if live_checks_enabled():
        run_live_check(current_app._get_current_object())
        started = True
    if updater_active() is not False:
        request_file = Path(current_app.config["PROGRAM_UPDATE_CHECK_REQUEST_FILE"])
        if request_file.exists():
            return True
        try:
            request_program_update_check()
        except OSError:
            return started
        return True
    return started


def _format_epoch(value):
    if not value:
        return None
    return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _replication_status():
    manager = current_app.extensions["replication_manager"]
    data_manager = current_app.extensions["data_replication_manager"]
    return {
        "is_replica": manager.is_replica,
        "primary_url": manager.primary_url,
        "last_sync_at": _format_epoch(manager.last_sync_at),
        "last_error": manager.last_error,
        "token_configured": bool(manager.token),
        "data_last_sync_at": _format_epoch(data_manager.last_sync_at),
        "data_last_error": data_manager.last_error,
    }


def _signin_view(database):
    from . import accounts, mailer

    rules = accounts.policy(database)
    smtp = mailer.settings(database)
    smtp["smtp_password"] = "saved" if smtp["smtp_password"] else ""  # never shown
    from . import cloudflare, mailserver

    builtin = mailer.mode(database) == "builtin" and rules["mail"]
    smtp["mode"] = mailer.mode(database)
    smtp["builtin"] = {
        "records": mailserver.records(database) if builtin else [],
        "check": mailserver._json(database, mailserver.CHECK_SETTING) or {},
        "outbox": mailserver.outbox() if builtin else [],
        "cloudflare": builtin and cloudflare.enabled(database)
        and bool(cloudflare.domain_zone(database, mailserver.sender_domain(database))),
        "port": mailserver.SMTP_PORT,
    }
    return {**rules, "github_on": get_setting(database, "signin_github") == "1",
            "email_link_on": get_setting(database, "signin_email_link") == "1", "smtp": smtp,
            "contact_email": get_setting(database, "contact_email") or ""}


def _settings_back(anchor):
    return redirect(url_for("admin.dashboard", section="updates") + f"#{anchor}")


@bp.post("/signin")
@login_required
def signin_settings():
    validate_csrf()
    if not is_admin():
        abort(403)
    from . import accounts

    database = get_db()
    accounts.save_policy(database, request.form)
    database.commit()
    flash("Sign-in settings saved.", "success")
    return _settings_back("signin")


@bp.post("/email")
@login_required
def mail_settings():
    validate_csrf()
    if not is_admin():
        abort(403)
    from . import mailer

    database = get_db()
    try:
        contact = (request.form.get("contact_email") or "").strip()
        if contact and not mailer.EMAIL_RE.fullmatch(contact):
            raise ValueError("The contact address must be an email address, like help@example.com.")
        mailer.save(database, request.form)
        if "contact_email" in request.form:
            set_setting(database, "contact_email", contact or None)
    except ValueError as exc:
        database.rollback()
        flash(str(exc), "error")
    else:
        database.commit()
        flash("Email settings saved." if mailer.configured(database) else "Email is turned off.", "success")
    return _settings_back("email")


@bp.post("/email/test")
@login_required
def test_mail():
    validate_csrf()
    if not is_admin():
        abort(403)
    from . import mailer

    database = get_db()
    subject, body = "WebManager test email", "This is a test email from WebManager. Email works.\n"
    if mailer.configured(database) and mailer.mode(database) == "builtin":
        from . import mailserver

        if not mailer.EMAIL_RE.fullmatch(g.user["email"] or ""):
            flash("Your account has no email address to send the test to.", "error")
            return _settings_back("email")
        try:
            result = mailserver.send_now(database, g.user["email"], subject, body)
        except mailserver.DeliveryError as exc:
            advice = ""
            if f"port {mailserver.SMTP_PORT}" in str(exc):
                advice = (" This network (or its internet provider) probably blocks outgoing port 25, which "
                          "the built-in mail server needs. Ask the provider to open it, or choose Another mail "
                          "server instead.")
            elif not exc.permanent:
                advice = " It stays in the outbox and is tried again in a few minutes."
            flash(f"The test email wasn't delivered: {exc}.{advice}", "error")
        else:
            flash(f"Sent a test email to {g.user['email']} ({result}). If it's in spam, check the DNS records "
                  "below.", "success")
        return _settings_back("email")
    try:
        mailer.send(database, g.user["email"] or "", subject, body)
    except mailer.MailError as exc:
        flash(f"The test email wasn't sent: {exc}", "error")
    else:
        flash(f"Sent a test email to {g.user['email']}.", "success")
    return _settings_back("email")


@bp.post("/email/dns")
@login_required
def mail_dns_check():
    """Look up the sender domain's SPF, DKIM and DMARC records."""
    validate_csrf()
    if not is_admin():
        abort(403)
    from . import mailserver

    database = get_db()
    outcome = mailserver.check(database)
    database.commit()
    missing = [kind for kind, state in outcome["records"].items() if state != "ok"]
    flash("All three DNS records are in place." if not missing
          else f"Still to fix: {', '.join(missing)}.", "success" if not missing else "warning")
    return _settings_back("email")


@bp.post("/email/cloudflare")
@login_required
def mail_dns_cloudflare():
    """Add the sender domain's records in Cloudflare."""
    validate_csrf()
    if not is_admin():
        abort(403)
    from . import mailserver

    database = get_db()
    for level, message in mailserver.add_in_cloudflare(database):
        flash(message, {"ok": "success"}.get(level, level))
    mailserver.check(database)
    database.commit()
    return _settings_back("email")


def _cloudflare_view(database):
    from . import cloudflare

    return {"settings": cloudflare.settings(database), "enabled": cloudflare.enabled(database),
            "summary": cloudflare.summary(database)}


@bp.post("/cloudflare")
@login_required
def cloudflare_settings():
    """Super admins: routing domains through Cloudflare."""
    validate_csrf()
    if not is_admin():
        abort(403)
    from . import cloudflare

    database = get_db()
    try:
        on = cloudflare.save_settings(database, request.form)
    except ValueError as exc:
        database.rollback()
        flash(str(exc), "error")
    else:
        database.commit()
        if on:
            cloudflare.request_sync(current_app)  # routes the domains that already exist
        flash("Cloudflare settings saved. Domains are routed in the background; press Test to check access."
              if on else "Cloudflare routing is turned off. Routes already made stay in Cloudflare.", "success")
    return redirect(url_for("admin.dashboard", section="updates") + "#cloudflare")


@bp.post("/cloudflare/test")
@login_required
def cloudflare_test():
    validate_csrf()
    if not is_admin():
        abort(403)
    from . import cloudflare

    for level, message in cloudflare.test(get_db()):
        flash(message, {"ok": "success", "warning": "warning"}.get(level, "error"))
    return redirect(url_for("admin.dashboard", section="updates") + "#cloudflare")


@bp.post("/cloudflare/record")
@login_required
def cloudflare_add_record():
    """Add the missing DNS record for an exact route in another tunnel."""
    validate_csrf()
    if not is_admin():
        abort(403)
    from . import cloudflare

    database = get_db()
    ok, message = cloudflare.add_tunnel_record(database, request.form.get("tunnel_id", ""),
                                               request.form.get("hostname", ""))
    flash(message, "success" if ok else "error")
    if ok:
        cloudflare.request_sync(current_app)
    return redirect(url_for("admin.dashboard", section="updates") + "#cloudflare")


@bp.post("/cloudflare/sync")
@login_required
def cloudflare_sync():
    validate_csrf()
    if not is_admin():
        abort(403)
    from . import cloudflare

    if not cloudflare.enabled(get_db()):
        flash("Set up Cloudflare first.", "error")
    else:
        cloudflare.request_sync(current_app)
        flash("Syncing with Cloudflare in the background. Refresh in a minute to see each route's state.", "success")
    return redirect(url_for("admin.dashboard", section="updates") + "#cloudflare")


def _github_app_view(database):
    from . import github

    configured = github.client(database)
    try:
        callback = github.callback_url()
    except RuntimeError:
        callback = ""
    client_id = get_setting(database, github.CLIENT_ID_SETTING) or ""
    configured_app = github.app(database)
    return {
        "configured": configured is not None,
        "client_id": client_id,
        # What the saved client ID belongs to: "Iv…" a GitHub App, "Ov…" an OAuth App.
        "client_kind": ("app" if github.is_app_client_id(client_id) else "oauth") if client_id else None,
        "app_ready": configured_app is not None,
        "app_id": get_setting(database, github.APP_ID_SETTING) or "",
        "app_client_id": get_setting(database, github.APP_CLIENT_ID_SETTING) or "",
        "app_has_secret": bool(get_setting(database, github.APP_CLIENT_SECRET_SETTING)),
        "app_has_key": bool(get_setting(database, github.APP_PRIVATE_KEY_SETTING)),
        "app_url": get_setting(database, github.APP_URL_SETTING) or "",
        "oauth_connections": database.execute(
            "SELECT COUNT(*) FROM users WHERE github_token IS NOT NULL AND COALESCE(github_kind, '') != 'app'"
        ).fetchone()[0],
        "pinned": (get_setting(database, github.CALLBACK_SETTING) or ""),
        "callback": callback,
        "homepage": callback.rsplit("/github/", 1)[0] if callback else "",
        "connected": database.execute("SELECT COUNT(*) FROM users WHERE github_token IS NOT NULL").fetchone()[0],
    }


@bp.post("/github")
@login_required
def github_settings():
    """Super admins: the GitHub OAuth App people connect their accounts through."""
    validate_csrf()
    if not is_admin():
        abort(403)
    from . import github

    database = get_db()
    try:
        github.save_settings(database, request.form.get("github_client_id", ""),
                             request.form.get("github_client_secret", ""),
                             request.form.get("github_callback_url", ""))
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        if request.form.get("github_client_id", "").strip() and github.client(database) is None:
            database.rollback()
            flash("Paste the client secret too.", "error")
        else:
            database.commit()
            flash("GitHub settings saved." if github.client(database) else "GitHub connections are turned off.",
                  "success")
    return redirect(url_for("admin.dashboard", section="updates") + "#github-app")


@bp.post("/github/app")
@login_required
def github_app_settings():
    """Super admins: the GitHub App for read-only connections."""
    validate_csrf()
    if not is_admin():
        abort(403)
    from . import github

    database = get_db()
    try:
        github.save_app_settings(database, request.form)
    except ValueError as exc:
        database.rollback()
        flash(str(exc), "error")
    else:
        database.commit()
        flash("GitHub app saved: new connections are read-only." if github.app(database)
              else "GitHub app turned off.", "success")
    return redirect(url_for("admin.dashboard", section="updates") + "#github-app")


@bp.post("/replication/sync")
@login_required
def sync_replication():
    validate_csrf()
    if not is_admin():
        abort(403)
    manager = current_app.extensions["replication_manager"]
    if not manager.is_replica:
        flash("This server is not a replica; there is nothing to sync.", "error")
        return redirect(url_for("admin.dashboard", section="updates") + "#replication")
    config_manager = current_app.extensions.get("config_sync_manager")
    if config_manager is not None and config_manager.is_replica:
        config_manager.sync_once()
    if manager.sync_once():
        flash("Synced the latest config from the primary.", "success")
    else:
        flash(f"Could not sync from the primary: {manager.last_error}", "error")
    return redirect(url_for("admin.dashboard", section="updates") + "#replication")


@bp.post("/replication/promote")
@login_required
def promote_replica():
    """Fail over: this replica stops mirroring and starts serving sites and
    apps itself, using its last-synced data. In-memory only - see the
    flashed message for what makes it durable across a restart."""
    validate_csrf()
    if not is_admin():
        abort(403)
    manager = current_app.extensions["replication_manager"]
    data_manager = current_app.extensions["data_replication_manager"]
    if not manager.is_replica:
        flash("This server is already a primary.", "error")
        return redirect(url_for("admin.dashboard", section="updates") + "#replication")

    try:
        failover.write_promoted_marker(
            current_app, manager.primary_url, "system page",
            config_synced_at=manager.last_sync_at, data_synced_at=data_manager.last_sync_at,
        )
        permanent = True
    except OSError:
        permanent = False
    previous_primary = manager.primary_url
    manager.promote()
    data_manager.promote()
    if current_app.extensions.get("config_sync_manager"):
        current_app.extensions["config_sync_manager"].promote()
    current_app.config["REPLICA_OF"] = ""
    current_app.config["PROMOTED_FROM"] = previous_primary
    current_app.extensions["watchdog"].check_failover_now()
    current_app.extensions["runtime_manager"].restore_sites(include_apps=True)
    if current_app.config["AUTO_REFRESH_ENABLED"]:
        current_app.extensions["repository_refresh_manager"].start()

    flash(
        "This server is now the primary and is serving its sites and apps"
        + (
            ", and stays the primary after restarts. "
            if permanent
            else ". To keep it that way after a restart, remove WEBMANAGER_REPLICA_OF from "
            "/etc/webmanager/webmanager.env. "
        )
        + "If the old primary comes back, take it offline or join it to this server as a "
        "replica (System → Servers → Add a server), so only one server accepts changes.",
        "warning",
    )
    return redirect(url_for("admin.dashboard", section="updates") + "#replication")


@bp.post("/replication/sync-data")
@login_required
def sync_data_replication():
    validate_csrf()
    if not is_admin():
        abort(403)
    manager = current_app.extensions["data_replication_manager"]
    if not manager.is_replica:
        flash("This server is not a replica; there is nothing to sync.", "error")
        return redirect(url_for("admin.dashboard", section="updates") + "#replication")
    if manager.sync_once():
        flash("Synced the latest site/app data from the primary.", "success")
    else:
        flash(f"Could not sync data from the primary: {manager.last_error}", "error")
    return redirect(url_for("admin.dashboard", section="updates") + "#replication")


def _source_update_summary(database):
    rows = database.execute(
        """
        SELECT repositories.id, repositories.name, repositories.pending_commit,
               repositories.update_state, repositories.update_error,
               repositories.update_mode, repositories.last_checked_at,
               repositories.next_refresh_at,
               COUNT(sites.id) AS site_count
        FROM repositories LEFT JOIN sites ON sites.repository_id = repositories.id
        GROUP BY repositories.id
        ORDER BY repositories.name COLLATE NOCASE
        """
    ).fetchall()
    return {
        "total": len(rows),
        "pending": [row for row in rows if row["pending_commit"]],
        "failed": [row for row in rows if row["update_state"] == "failed"],
        "last_checked": max((row["last_checked_at"] or "" for row in rows), default="") or None,
    }


@bp.post("/limits")
@login_required
def update_default_limits():
    validate_csrf()
    if not is_admin():
        abort(403)
    try:
        sites = quotas.parse_limit(request.form.get("max_sites"))
        sources = quotas.parse_limit(request.form.get("max_sources"))
        apps = (
            quotas.parse_limit(request.form.get("max_apps"))
            if "max_apps" in request.form
            else None
        )
    except ValueError as exc:
        flash(str(exc) if "between" in str(exc) or "Enter" in str(exc) else "Limits must be whole numbers.", "error")
        return redirect(url_for("admin.dashboard", section="people"))
    database = get_db()
    quotas.set_defaults(database, sites, sources, apps)
    # Limits come from plans now: these are the default plan's.
    default_plan = plans.default_plan_id(database)
    if default_plan is not None:
        database.execute(
            "UPDATE plans SET max_sites = ?, max_sources = ?, max_apps = COALESCE(?, max_apps) WHERE id = ?",
            (sites, sources, apps, default_plan),
        )
    database.commit()
    describe = lambda n, noun: "unlimited " + noun + "s" if n == 0 else f"{n} {noun}{'' if n == 1 else 's'}"
    parts = [describe(sites, "site"), describe(sources, "source")]
    if apps is not None:
        parts.append(describe(apps, "app"))
    flash(
        f"Default limits saved: {', '.join(parts[:-1])} and {parts[-1]} per person.",
        "success",
    )
    return redirect(url_for("admin.dashboard", section="people"))


@bp.get("/system/metrics")
@login_required
def system_metrics_json():
    if not is_admin():
        abort(403)
    payload = system_metrics.collect(current_app)
    payload["mesh"] = current_app.extensions["mesh_hub"].entries()
    response = jsonify(payload)
    response.headers["Cache-Control"] = "no-store"
    return response


def _system_page(anchor=""):
    return redirect(url_for("admin.dashboard", section="updates") + anchor)


@bp.get("/activity")
@login_required
def activity_log():
    """Who did what, newest first."""
    if not is_admin():
        abort(403)
    query = request.args.get("q", "").strip()[:100]
    try:
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        page = 1
    per_page = 100
    rows, more = activity.recent(get_db(), per_page, (page - 1) * per_page, query)
    return render_template(
        "admin/activity.html", title="Activity", entries=rows, more=more, page=page, query=query,
    )


@bp.post("/backups")
@login_required
def create_backup():
    validate_csrf()
    if not is_admin():
        abort(403)
    try:
        path = backups.create_backup(current_app, "manual")
    except backups.BackupError as exc:
        flash(str(exc), "error")
    else:
        flash(f"Backup {path.name} made. Download a copy and keep it somewhere else.", "success")
    return _system_page("#backups")


@bp.get("/backups/<name>")
@login_required
def download_backup(name):
    if not is_admin():
        abort(403)
    path = backups.backup_path(current_app, name)
    if path is None:
        abort(404)
    activity.record(get_db(), "Downloaded a backup", name, user=g.user, path=request.path)
    response = send_file(path, as_attachment=True, download_name=name, mimetype="application/gzip")
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/notifications")
@login_required
def save_notifications():
    validate_csrf()
    if not is_admin():
        abort(403)
    try:
        url = notifications.validate_url(request.form.get("webhook_url", ""))
    except ValueError as exc:
        flash(str(exc), "error")
        return _system_page("#notifications")
    try:
        public_url = notifications.validate_url(request.form.get("public_url", "")).rstrip("/")
    except ValueError as exc:
        flash(f"WebManager's address: {exc}", "error")
        return _system_page("#notifications")
    database = get_db()
    set_setting(database, notifications.SETTING, url or None)
    set_setting(database, notifications.PUBLIC_URL_SETTING, public_url or None)
    database.commit()
    flash(
        "Notifications are on. Press Send a test to check the address." if url
        else "Notifications are off.",
        "success",
    )
    return _system_page("#notifications")


@bp.post("/notifications/test")
@login_required
def test_notification():
    validate_csrf()
    if not is_admin():
        abort(403)
    url = get_setting(get_db(), notifications.SETTING, "")
    if not url:
        flash("Save a webhook address first.", "error")
        return _system_page("#notifications")
    delivered, outcome = notifications.deliver(
        url, app=current_app, **notifications.sample_site_down(get_db())
    )
    flash(f"Test sent. {outcome}" if delivered else outcome, "success" if delivered else "error")
    return _system_page("#notifications")


@bp.get("/health.json")
@login_required
def health_json():
    """Run the health checks now (System page)."""
    if not is_admin():
        abort(403)
    payload = health.run_checks(health.gather_inputs(request.host))
    response = jsonify(payload)
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/apps")
@login_required
def apps_dashboard():
    """Every hosted app across every user, for admins. Distinct from a
    person's own Apps view under Sites, which only shows their apps."""
    if not is_admin():
        abort(403)
    database = get_db()
    runtime = current_app.extensions["runtime_manager"]
    apps_rows = database.execute(
        """
        SELECT sites.*, repositories.name AS repository_name,
               users.display_name AS owner_name, users.email AS owner_email
        FROM sites
        JOIN repositories ON repositories.id = sites.repository_id
        JOIN users ON users.id = sites.user_id
        WHERE sites.kind = 'app'
        ORDER BY sites.created_at DESC
        """
    ).fetchall()
    stats = runtime.stats_for_sites([row["id"] for row in apps_rows])
    ready, message = runtime.apps_status()
    allocation = app_limits.allocation(apps_rows, current_app.config)
    return render_template(
        "admin/apps.html",
        allocation=allocation,
        title="App hosting",
        active_section="apps",
        apps=apps_rows,
        stats=stats,
        apps_ready=ready,
        apps_message=message,
    )


@bp.get("/apps/stats.json")
@login_required
def apps_stats_json():
    if not is_admin():
        abort(403)
    database = get_db()
    site_ids = [
        row["id"]
        for row in database.execute("SELECT id FROM sites WHERE kind = 'app'").fetchall()
    ]
    runtime = current_app.extensions["runtime_manager"]
    stats = runtime.stats_for_sites(site_ids)
    response = jsonify({str(site_id): value for site_id, value in stats.items()})
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/sources/check-all")
@login_required
def check_all_sources():
    validate_csrf()
    if not is_admin():
        abort(403)
    database = get_db()
    count = database.execute("SELECT COUNT(*) FROM repositories").fetchone()[0]
    if current_app.config["AUTO_REFRESH_ENABLED"]:
        # The background checker picks these up on its next poll, so the
        # request returns immediately even with many repositories.
        database.execute(
            "UPDATE repositories SET next_refresh_at = CURRENT_TIMESTAMP"
        )
        database.commit()
        flash(
            f"Checking {count} source{'' if count == 1 else 's'} for updates. "
            "Results appear here within a minute.",
            "success",
        )
    else:
        manager = current_app.extensions["repository_refresh_manager"]
        for row in database.execute("SELECT id FROM repositories").fetchall():
            manager.refresh(row["id"], wait=False)
        flash(f"Checked {count} source{'' if count == 1 else 's'} for updates.", "success")
    return redirect(url_for("admin.dashboard", section="updates") + "#site-updates")


@bp.post("/updates/check")
@login_required
def check_program_update():
    validate_csrf()
    if not is_admin():
        abort(403)

    requested = False
    error = None
    if updater_active() is not False:
        try:
            request_program_update_check()
            requested = True
        except OSError as exc:
            error = str(exc)
    if live_checks_enabled():
        result = run_live_check(current_app._get_current_object(), wait=True, timeout=15)
        if result["state"] == "error":
            flash(f"Update check failed: {result['message']}", "error")
        elif result["state"] == "available":
            flash("Update check requested. A new version is available: review and approve it below.", "success")
        else:
            flash("Update check requested. WebManager is up to date.", "success")
    elif requested:
        flash("Update check requested. Refresh this page in a few seconds.", "success")
    else:
        flash(f"Could not request an update check: {error or 'the updater service is switched off.'}", "error")
    return redirect(url_for("admin.dashboard", section="updates") + "#updates")


@bp.post("/users/<int:user_id>")
@login_required
@admin_access_required(USERS_MANAGE)
def update_user(user_id):
    # Back to this person, with their record open, not to the top of the list.
    back = url_for("admin.dashboard", section="people") + f"#user-{user_id}"
    validate_csrf()
    database = get_db()
    user = database.execute(
        "SELECT * FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()
    if user is None:
        abort(404)
    if user["is_admin"] and not is_admin():
        abort(403)

    active = request.form.get("is_active") == "on"
    if not is_admin():
        admin = bool(user["is_admin"])
    elif "role" in request.form:
        admin = request.form.get("role") == "admin"
    else:
        admin = request.form.get("is_admin") == "on"
    if user_id == g.user["id"] and not active:
        flash("You cannot disable your own account.", "error")
        return redirect(back)

    if user["is_admin"] and (not admin or not active):
        active_admins = database.execute(
            "SELECT COUNT(*) AS count FROM users WHERE is_admin = 1 AND is_active = 1"
        ).fetchone()["count"]
        if active_admins <= 1:
            flash("The final active administrator cannot be disabled or demoted.", "error")
            return redirect(back)

    group_ids = {
        int(value)
        for value in request.form.getlist("groups")
        if value.isdigit()
    }
    valid_group_ids = {
        row["id"]
        for row in database.execute("SELECT id FROM groups").fetchall()
    }
    if not group_ids <= valid_group_ids:
        abort(400, "Unknown team.")
    if not is_admin() and group_ids:
        delegated_permissions = {
            row["permission_code"]
            for row in database.execute(
                f"""
                SELECT DISTINCT permission_code
                FROM group_permissions
                WHERE group_id IN ({",".join("?" for _ in group_ids)})
                """,
                tuple(sorted(group_ids)),
            ).fetchall()
        }
        if not delegated_permissions <= delegable():
            abort(403)

    username, display_name, email = user["username"], user["display_name"], user["email"]
    if is_admin() and "username" in request.form:
        try:
            username, display_name, email = _account_details(database, user, request.form)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(back)

    plan_id = user["plan_id"]
    if is_admin() and "plan_id" in request.form:
        raw_plan = request.form.get("plan_id", "")
        if raw_plan == "":
            plan_id = None  # the default plan
        elif raw_plan.isdigit() and database.execute("SELECT 1 FROM plans WHERE id = ?", (int(raw_plan),)).fetchone():
            plan_id = int(raw_plan)
        else:
            abort(400, "Unknown plan.")

    app_max_memory_mb, app_max_cpus = user["app_max_memory_mb"], user["app_max_cpus"]
    if is_admin() and "max_app_memory_mb" in request.form:
        try:
            caps = plans.parse_app_caps(request.form, allow_blank=True)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(back)
        app_max_memory_mb, app_max_cpus = caps["max_app_memory_mb"], caps["max_app_cpus"]

    can_add_domains, max_domains = user["can_add_domains"], user["max_domains"]
    if is_admin() and "can_add_domains" in request.form:
        raw = request.form.get("can_add_domains", "")
        if raw not in ("", "0", "1"):
            abort(400, "Unknown choice.")
        can_add_domains = None if raw == "" else int(raw)
        try:
            max_domains = plans.parse_domain_limit(request.form.get("max_domains"), allow_blank=True)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(back)

    max_sites, max_sources, max_apps = user["max_sites"], user["max_sources"], user["max_apps"]
    if is_admin() and "max_sites" in request.form:
        try:
            max_sites = quotas.parse_limit(request.form.get("max_sites"), allow_blank=True)
            max_sources = quotas.parse_limit(request.form.get("max_sources"), allow_blank=True)
            if "max_apps" in request.form:
                max_apps = quotas.parse_limit(request.form.get("max_apps"), allow_blank=True)
        except ValueError as exc:
            flash(str(exc) if "between" in str(exc) else "Limits must be whole numbers.", "error")
            return redirect(back)
    database.execute(
        """
        UPDATE users SET is_active = ?, is_admin = ?, max_sites = ?, max_sources = ?, max_apps = ?,
                         username = ?, display_name = ?, email = ?, plan_id = ?,
                         app_max_memory_mb = ?, app_max_cpus = ?, can_add_domains = ?, max_domains = ?
        WHERE id = ?
        """,
        (int(active), int(admin), max_sites, max_sources, max_apps, username, display_name, email, plan_id,
         app_max_memory_mb, app_max_cpus, can_add_domains, max_domains, user_id),
    )
    database.execute("DELETE FROM user_groups WHERE user_id = ?", (user_id,))
    database.executemany(
        "INSERT INTO user_groups (user_id, group_id) VALUES (?, ?)",
        ((user_id, group_id) for group_id in sorted(group_ids)),
    )
    database.commit()
    flash(f"Updated {display_name or username}.", "success")
    return redirect(back)


USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,31}$")
EMAIL_RE = re.compile(r"^[^@\s,]+@[^@\s,]+\.[^@\s,]+$")


def _account_details(database, user, form):
    """(username, display name, email) from a super admin's edit. An account
    linked to Google keeps the email Google gives it. Raises ValueError."""
    username = (form.get("username") or "").strip()
    if not USERNAME_RE.fullmatch(username):
        raise ValueError("Usernames are 3-32 letters, digits, dots, dashes or underscores.")
    if database.execute(
        "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE AND id != ?", (username, user["id"])
    ).fetchone():
        raise ValueError(f"The username {username} is already taken.")
    display_name = " ".join((form.get("display_name") or "").split())
    if len(display_name) > 100:
        raise ValueError("Names can be at most 100 characters.")
    if activity.is_reserved_name(display_name):
        raise ValueError("That name is reserved for WebManager itself. Choose another.")
    email = user["email"]
    if not user["google_sub"] and "email" in form:
        email = (form.get("email") or "").strip().lower() or None
        if email is not None:
            if len(email) > 254 or not EMAIL_RE.fullmatch(email):
                raise ValueError("Enter a valid email address.")
            if database.execute(
                "SELECT 1 FROM users WHERE email = ? COLLATE NOCASE AND id != ?", (email, user["id"])
            ).fetchone():
                raise ValueError(f"Another account already uses {email}.")
    return username, display_name or None, email


@bp.post("/users/<int:user_id>/delete")
@login_required
def delete_user(user_id):
    """Super admins only. Sites and sources are never deleted along with an
    account (their files, containers and web server settings would be left
    behind): those must be removed first."""
    validate_csrf()
    if not is_admin():
        abort(403)
    database = get_db()
    user = database.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if user is None:
        abort(404)
    name = user["display_name"] or user["username"]
    back = redirect(url_for("admin.dashboard", section="people"))
    if user_id == g.user["id"]:
        flash("You can't delete your own account.", "error")
        return back
    if user["is_admin"] and user["is_active"]:
        remaining = database.execute(
            "SELECT COUNT(*) AS count FROM users WHERE is_admin = 1 AND is_active = 1 AND id != ?", (user_id,)
        ).fetchone()["count"]
        if remaining < 1:
            flash("The final active administrator can't be deleted.", "error")
            return back
    sites = database.execute("SELECT COUNT(*) AS count FROM sites WHERE user_id = ?", (user_id,)).fetchone()["count"]
    sources = database.execute(
        "SELECT COUNT(*) AS count FROM repositories WHERE user_id = ?", (user_id,)
    ).fetchone()["count"]
    if sites or sources:
        owned = " and ".join(
            part for part in (
                f"{sites} site{'' if sites == 1 else 's'}" if sites else "",
                f"{sources} Git source{'' if sources == 1 else 's'}" if sources else "",
            ) if part
        )
        flash(f"{name} still owns {owned}. Delete them first, or disable the account instead.", "error")
        return back
    from . import own_domains

    outcomes = own_domains.release_account(database, user_id, current_app.extensions.get("runtime_manager"))
    database.execute("DELETE FROM users WHERE id = ?", (user_id,))
    database.commit()
    moved = own_domains.summary_outcomes(outcomes)
    flash(f"Deleted the account of {name}." + (f" Their own domains were removed: {moved}." if moved else ""),
          "success")
    return back


def _who_hosts_apps(database, users, plan_list, default_plan) -> dict:
    """{user id: may host apps} from their plan or their teams."""
    by_id = {plan["id"]: plan for plan in plan_list}
    from_teams = {
        row["user_id"]
        for row in database.execute(
            """
            SELECT user_groups.user_id FROM user_groups
            JOIN group_permissions ON group_permissions.group_id = user_groups.group_id
            WHERE group_permissions.permission_code = 'apps.host'
            """
        ).fetchall()
    }
    result = {}
    for user in users:
        plan = by_id.get(user["plan_id"]) or by_id.get(default_plan)
        result[user["id"]] = bool(user["is_admin"] or user["id"] in from_teams or (plan and plan["can_host_apps"]))
    return result


# ---------------------------------------------------------------------------
# Plans (super admins): named limits such as Starter, Basic, Advanced.
# ---------------------------------------------------------------------------
def _plans_back():
    return redirect(url_for("admin.dashboard", section="plans"))


def _super_admin_post():
    validate_csrf()
    if not is_admin():
        abort(403)


@bp.post("/plans")
@login_required
def create_plan():
    _super_admin_post()
    database = get_db()
    try:
        values = plans.parse(request.form)
    except ValueError as exc:
        flash(str(exc), "error")
        return _plans_back()
    if database.execute("SELECT 1 FROM plans WHERE name = ? COLLATE NOCASE", (values["name"],)).fetchone():
        flash(f"There is already a plan called {values['name']}.", "error")
        return _plans_back()
    position = database.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM plans").fetchone()[0]
    database.execute(
        """
        INSERT INTO plans (name, max_sites, max_apps, max_sources, can_host_apps, position,
                           max_app_memory_mb, max_app_cpus, can_add_domains, max_domains)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (values["name"], values["max_sites"], values["max_apps"], values["max_sources"],
         values["can_host_apps"], position, values["max_app_memory_mb"], values["max_app_cpus"],
         values["can_add_domains"], values["max_domains"]),
    )
    database.commit()
    flash(f"Added the {values['name']} plan.", "success")
    return _plans_back()


@bp.post("/plans/<int:plan_id>")
@login_required
def update_plan(plan_id):
    _super_admin_post()
    database = get_db()
    if database.execute("SELECT 1 FROM plans WHERE id = ?", (plan_id,)).fetchone() is None:
        abort(404)
    try:
        values = plans.parse(request.form)
    except ValueError as exc:
        flash(str(exc), "error")
        return _plans_back()
    if database.execute(
        "SELECT 1 FROM plans WHERE name = ? COLLATE NOCASE AND id != ?", (values["name"], plan_id)
    ).fetchone():
        flash(f"There is already a plan called {values['name']}.", "error")
        return _plans_back()
    database.execute(
        """
        UPDATE plans SET name = ?, max_sites = ?, max_apps = ?, max_sources = ?, can_host_apps = ?,
                         max_app_memory_mb = ?, max_app_cpus = ?, can_add_domains = ?, max_domains = ?
        WHERE id = ?
        """,
        (values["name"], values["max_sites"], values["max_apps"], values["max_sources"],
         values["can_host_apps"], values["max_app_memory_mb"], values["max_app_cpus"],
         values["can_add_domains"], values["max_domains"], plan_id),
    )
    database.commit()
    flash(f"Saved the {values['name']} plan. Existing sites are never removed; people over a new limit just can't add more.", "success")
    return _plans_back()


@bp.post("/plans/<int:plan_id>/default")
@login_required
def default_plan(plan_id):
    _super_admin_post()
    database = get_db()
    plan = database.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    if plan is None:
        abort(404)
    plans.set_default(database, plan_id)
    database.commit()
    flash(f"New people now start on the {plan['name']} plan.", "success")
    return _plans_back()


@bp.post("/plans/<int:plan_id>/delete")
@login_required
def delete_plan(plan_id):
    _super_admin_post()
    database = get_db()
    plan = database.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    if plan is None:
        abort(404)
    if plan_id == plans.default_plan_id(database):
        flash("The default plan can't be deleted. Make another plan the default first.", "error")
        return _plans_back()
    moved = database.execute("UPDATE users SET plan_id = NULL WHERE plan_id = ?", (plan_id,)).rowcount
    database.execute("DELETE FROM plans WHERE id = ?", (plan_id,))
    database.commit()
    flash(
        f"Deleted the {plan['name']} plan."
        + (f" {moved} {'person is' if moved == 1 else 'people are'} on the default plan now." if moved else ""),
        "success",
    )
    return _plans_back()


@bp.post("/groups")
@login_required
@admin_access_required(GROUPS_MANAGE)
def create_group():
    validate_csrf()
    database = get_db()
    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    if not GROUP_NAME_RE.fullmatch(name):
        flash("Team names must be 2-60 letters, numbers, spaces, dots, dashes, or underscores.", "error")
        return redirect(url_for("admin.dashboard", section="teams"))
    permissions = _selected_permissions(database)
    try:
        cursor = database.execute(
            "INSERT INTO groups (name, description) VALUES (?, ?)",
            (name, description[:300] or None),
        )
        database.executemany(
            "INSERT INTO group_permissions (group_id, permission_code) VALUES (?, ?)",
            ((cursor.lastrowid, code) for code in sorted(permissions)),
        )
        database.commit()
    except sqlite3.IntegrityError:
        database.rollback()
        flash("A team with that name already exists.", "error")
    else:
        flash(f"Team {name} created.", "success")
    return redirect(url_for("admin.dashboard", section="teams"))


@bp.post("/groups/<int:group_id>")
@login_required
@admin_access_required(GROUPS_MANAGE)
def update_group(group_id):
    validate_csrf()
    database = get_db()
    group = database.execute("SELECT * FROM groups WHERE id = ?", (group_id,)).fetchone()
    if group is None:
        abort(404)
    existing_permissions = {
        row["permission_code"]
        for row in database.execute(
            "SELECT permission_code FROM group_permissions WHERE group_id = ?",
            (group_id,),
        ).fetchall()
    }
    if not is_admin() and not existing_permissions <= delegable():
        abort(403)
    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    if not GROUP_NAME_RE.fullmatch(name):
        flash("Enter a valid team name.", "error")
        return redirect(url_for("admin.dashboard", section="teams"))
    permissions = _selected_permissions(database)
    try:
        database.execute(
            """
            UPDATE groups
            SET name = ?, description = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (name, description[:300] or None, group_id),
        )
        database.execute("DELETE FROM group_permissions WHERE group_id = ?", (group_id,))
        database.executemany(
            "INSERT INTO group_permissions (group_id, permission_code) VALUES (?, ?)",
            ((group_id, code) for code in sorted(permissions)),
        )
        database.commit()
    except sqlite3.IntegrityError:
        database.rollback()
        flash("A team with that name already exists.", "error")
    else:
        flash(f"Team {name} updated.", "success")
    return redirect(url_for("admin.dashboard", section="teams"))


@bp.post("/groups/<int:group_id>/delete")
@login_required
@admin_access_required(GROUPS_MANAGE)
def delete_group(group_id):
    validate_csrf()
    database = get_db()
    group = database.execute("SELECT * FROM groups WHERE id = ?", (group_id,)).fetchone()
    if group is None:
        abort(404)
    existing_permissions = {
        row["permission_code"]
        for row in database.execute(
            "SELECT permission_code FROM group_permissions WHERE group_id = ?",
            (group_id,),
        ).fetchall()
    }
    if not is_admin() and not existing_permissions <= delegable():
        abort(403)
    database.execute("DELETE FROM groups WHERE id = ?", (group_id,))
    database.commit()
    flash(f"Team {group['name']} deleted.", "success")
    return redirect(url_for("admin.dashboard", section="teams"))
