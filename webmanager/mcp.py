"""The Claude connector: an MCP server at /mcp (Streamable HTTP, stateless,
one JSON answer per POST).

It only accepts access tokens issued by mcp_oauth.py; a signed-in session, the
status token and the peer token are not credentials for it. Every call acts
for the person who approved the connection and sees what they see on the
dashboard: their own sites and the ones shared with them, and the server
itself only for a super admin.

Changes (only for a connection the person approved with "Let it make changes
too", the "write" scope) are never made here: each one runs the dashboard's own
action for that person inside this process (_act), so the same checks, limits,
messages and activity log apply as when they press the button. Out of reach on
purpose: people's accounts and permissions, sign-in, credentials (GitHub,
Cloudflare, email), WebManager's settings, raw Nginx configuration, and adding,
removing or promoting servers.

Never returned: secret app variables, local paths, Nginx config, settings and
tokens; every error text goes through scrub() first (the same answer the
status feed gives, status_api.py).
"""

import contextvars
import json
import re
import time

from flask import Blueprint, abort, current_app, g, jsonify, request, session, url_for
from flask.globals import request_ctx
from werkzeug.exceptions import HTTPException

from . import mcp_oauth, version
from .db import get_db
from .redact import scrub
from .security import CONNECTOR_ENVIRON, connector_request

bp = Blueprint("mcp", __name__)

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
CALLS_PER_MINUTE = 120
INSTRUCTIONS = (
    "A WebManager server: the websites and apps it hosts for the person who connected (their own and the "
    "ones shared with them), each one's status, addresses, uptime, source and last error, their sources "
    "(Git repositories), domains, teams and recent activity. For a super admin also the server itself: "
    "version and updates, CPU, memory and disk, replication and failover, the other servers in its group, "
    "health checks and backups. Start with get_overview. Times are ISO 8601 (UTC), percentages are numbers "
    "0-100. "
)
CAN_CHANGE = (
    "This connection may also change things, with the same rights as the person on the dashboard: start, "
    "stop, restart, deploy, update, share and delete sites, apps and sources, and for a super admin backups, "
    "WebManager updates, domains and the other servers. Every change is recorded in the activity log. "
    "Deleting can't be undone: say what will be deleted and get a clear yes first. To put a new site "
    "online: add_source, then get_source to see what it holds, then deploy."
)
READ_ONLY = (
    "This connection is read-only: nothing can be changed through it. To allow changes, the person "
    "disconnects it on Your account and connects again with \"Let it make changes too\" ticked."
)


class ToolError(Exception):
    """A problem to tell the caller about (anything else is "Internal error")."""


# -- arguments (the JSON Schema is advisory, so they are checked here) ---------
def _arguments(supplied, spec) -> dict:
    supplied = supplied if isinstance(supplied, dict) else {}
    for key in supplied:
        if key not in spec:
            raise ToolError(f"Unknown argument: {str(key)[:50]}")
    checked = {}
    for key, rule in spec.items():
        value = supplied.get(key)
        if value in (None, "") or (value in ({}, []) and rule["type"] in ("object", "array")):
            if rule.get("required"):
                raise ToolError(f"{key} is required")
            checked[key] = rule.get("default")
            continue
        if rule["type"] == "boolean":
            if isinstance(value, str) and value.lower() in ("true", "yes", "on", "false", "no", "off"):
                value = value.lower() in ("true", "yes", "on")
            if not isinstance(value, bool):
                raise ToolError(f"{key} must be true or false")
        elif rule["type"] == "object":
            if not isinstance(value, dict) or len(value) > 200:
                raise ToolError(f"{key} must be an object of names and values")
            for name, item in value.items():
                if isinstance(item, bool) or not isinstance(item, (str, int, float)):
                    raise ToolError(f"{key}: the value of {str(name)[:50]} must be text or a number")
            value = {str(name)[:200]: str(item)[:20000] for name, item in value.items()}
        elif rule["type"] == "array":
            if not isinstance(value, list) or len(value) > 200 or not all(isinstance(item, str) for item in value):
                raise ToolError(f"{key} must be a list of names")
            value = [item[:200] for item in value]
        elif rule["type"] == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                raise ToolError(f"{key} must be a number")
            try:
                value = float(value)
            except ValueError as error:
                raise ToolError(f"{key} must be a number") from error
            if value != value or not rule["minimum"] <= value <= rule["maximum"]:
                raise ToolError(f"{key} must be a number from {rule['minimum']} to {rule['maximum']}")
        elif rule["type"] == "integer":
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                raise ToolError(f"{key} must be a whole number")
            try:
                number = int(value)
            except ValueError as error:
                raise ToolError(f"{key} must be a whole number") from error
            if number != float(value) or not rule["minimum"] <= number <= rule["maximum"]:
                raise ToolError(f"{key} must be a whole number from {rule['minimum']} to {rule['maximum']}")
            value = number
        else:
            value = str(value)[:rule.get("maxLength", 200)]
            if "enum" in rule and value not in rule["enum"]:
                raise ToolError(f"{key} must be one of: {', '.join(rule['enum'])}")
        checked[key] = value
    return checked


def _schema(spec) -> dict:
    schema = {
        "type": "object",
        "properties": {
            key: {
                **{name: value for name, value in rule.items() if name != "required"},
                **({"additionalProperties": {"type": "string"}} if rule["type"] == "object" else {}),
                **({"items": {"type": "string"}} if rule["type"] == "array" else {}),
            }
            for key, rule in spec.items()
        },
        "additionalProperties": False,
    }
    required = [key for key, rule in spec.items() if rule.get("required")]
    if required:
        schema["required"] = required
    return schema


LIMIT = {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "default": DEFAULT_LIMIT,
         "description": "How many to return"}
OFFSET = {"type": "integer", "minimum": 0, "maximum": 1_000_000, "default": 0,
          "description": "How many to skip (next_offset of the answer before)"}


def _page(items, offset, limit) -> dict:
    chosen = items[offset:offset + limit]
    page = {"total": len(items), "offset": offset, "items": chosen}
    if offset + len(chosen) < len(items):
        page["next_offset"] = offset + len(chosen)
    return page


# -- what the person may see ----------------------------------------------------
def _feed():
    feed = current_app.extensions["status_feed"]
    feed._start_background()  # health checks and container details, kept fresh from now on
    return feed


def _sites() -> list[dict]:
    """The sites this person may view, as the status feed describes them, plus
    whose they are."""
    from .deployments import visible_sites

    database = get_db()
    rows, _show_all = visible_sites(database)
    mine = {row["id"]: row for row in rows}
    sites = []
    for entry in _feed()._sites(database):
        row = mine.get(entry["id"])
        if row is None:
            continue
        sites.append({
            **entry,
            "yours": row["user_id"] == g.user["id"],
            "owner": row["owner_name"] or row["owner_email"],
            "pool": row["pool_name"],
            "created_at": _iso(row["created_at"]),
        })
    return sites


def _iso(value):
    from .status_api import _iso as iso

    return iso(value)


def _needs_attention(site) -> str | None:
    source = site.get("source") or {}
    if site["status"] == "error":
        return "error"
    if site["answering"] is False:
        return "not answering"
    if source.get("update_state") == "failed":
        return "source update failed"
    if source.get("pending_commit"):
        return "source update waiting for approval"
    return None


def _admin_only():
    if not g.user["is_admin"]:
        raise ToolError("Only a super admin can see the server itself. Your sites: list_sites.")


def _server_view() -> dict:
    built = _feed().build()
    built.pop("sites", None)
    built.pop("schema", None)
    health = built.pop("health", None)
    built["health"] = {"checked_at": health["checked_at"], "counts": health["counts"]} if health else None
    return built


# -- the tools ---------------------------------------------------------------
def get_overview(_args):
    sites = _sites()
    by_status: dict[str, int] = {}
    for site in sites:
        by_status[site["status"]] = by_status.get(site["status"], 0) + 1
    attention = [
        {"id": site["id"], "name": site["name"], "kind": site["kind"], "problem": problem,
         "last_error": site["last_error"]}
        for site in sites if (problem := _needs_attention(site))
    ]
    overview = {
        "generated_at": _iso(time.time()),
        "signed_in_as": {
            "name": g.user["display_name"] or g.user["email"] or g.user["username"],
            "super_admin": bool(g.user["is_admin"]),
        },
        "can_change_things": bool(g.mcp_connection["can_change"]),
        "webmanager_version": version.VERSION,
        "sites": {
            "total": len(sites),
            "yours": sum(1 for site in sites if site["yours"]),
            "apps": sum(1 for site in sites if site["kind"] == "app"),
            "by_status": by_status,
            "not_answering": sum(1 for site in sites if site["answering"] is False),
            "needing_attention": attention[:MAX_LIMIT],
        },
    }
    if g.user["is_admin"]:
        overview["server"] = _server_view()
    return overview


LIST_SITES = {
    "kind": {"type": "string", "enum": ["static", "app"], "description": "Only websites (static) or only apps"},
    "status": {"type": "string", "description": "Only this status, e.g. running, stopped, error"},
    "attention": {"type": "string", "enum": ["yes"], "description": "yes: only sites with a problem"},
    "limit": LIMIT,
    "offset": OFFSET,
}


def list_sites(args):
    sites = _sites()
    if args["kind"]:
        sites = [site for site in sites if site["kind"] == args["kind"]]
    if args["status"]:
        sites = [site for site in sites if site["status"] == args["status"]]
    if args["attention"]:
        sites = [site for site in sites if _needs_attention(site)]
    brief = [
        {
            "id": site["id"], "name": site["name"], "kind": site["kind"], "status": site["status"],
            "hostnames": site["hostnames"], "answering": site["answering"], "down_since": site["down_since"],
            "uptime_30d_percent": (site["uptime_30d"] or {}).get("percent"),
            "yours": site["yours"], "owner": site["owner"], "problem": _needs_attention(site),
        }
        for site in sites
    ]
    return _page(brief, args["offset"], args["limit"])


GET_SITE = {
    "site_id": {"type": "integer", "minimum": 1, "maximum": 2**31, "required": True,
                "description": "The site's id (see list_sites)"},
}


def get_site(args):
    site = next((site for site in _sites() if site["id"] == args["site_id"]), None)
    if site is None:
        raise ToolError(f"No site {args['site_id']} that you can see. Yours: list_sites.")
    days = get_db().execute(
        "SELECT day, checks, failures FROM site_uptime WHERE site_id = ? AND day >= date('now', '-14 days') "
        "ORDER BY day DESC",
        (site["id"],),
    ).fetchall()
    from .deployments import can_manage_site
    from .sharing import ROLES, can_share, shares_of

    database = get_db()
    row = database.execute("SELECT * FROM sites WHERE id = ?", (site["id"],)).fetchone()
    shared_with = None
    if can_share(row):
        shared_with = [
            {"share_id": share["id"], "team": share["team_name"],
             "person": None if share["team_id"] else _person(share), "can": ROLES[share["role"]].lower()}
            for share in shares_of(database, site["id"])
        ]
    return {
        **site,
        "you_can_manage": bool(can_manage_site(row, database)),
        "shared_with": shared_with,
        "problem": _needs_attention(site),
        "uptime_by_day": [
            {"day": row["day"], "checks": row["checks"], "failures": row["failures"],
             "percent": round(100 * (row["checks"] - row["failures"]) / row["checks"], 2) if row["checks"] else None}
            for row in days
        ],
    }


def get_server(_args):
    _admin_only()
    return _server_view()


def get_health(_args):
    _admin_only()
    health = _feed()._health
    if health is None:
        return {"checked_at": None, "note": "The first health check is still running. Ask again in a minute."}
    return health


def list_backups(args):
    _admin_only()
    from .backups import list_backups as backups

    scheduler = current_app.extensions.get("backup_scheduler")
    failure = getattr(scheduler, "last_failure", None)
    items = [
        {"name": item["name"], "size_bytes": item["size"], "created_at": _iso(item["created_at"]),
         "age_seconds": int(item["age_seconds"])}
        for item in backups(current_app)
    ]
    return {
        **_page(items, args["offset"], args["limit"]),
        "keep": current_app.config.get("BACKUP_KEEP"),
        "enabled": bool(current_app.config.get("BACKUPS_ENABLED")),
        "last_failure": {"message": scrub(failure["message"], 300), "at": _iso(failure["at"])} if failure else None,
    }


LIST_ACTIVITY = {
    "query": {"type": "string", "description": "Only entries with this text (who, what or the detail)"},
    "failed": {"type": "string", "enum": ["yes"], "description": "yes: only what failed"},
    "limit": LIMIT,
    "offset": OFFSET,
}


def list_activity(args):
    """Everyone's for a super admin (the System → Logs page), else your own."""
    where, parameters = [], []
    if not g.user["is_admin"]:
        where.append("user_id = ?")
        parameters.append(g.user["id"])
    if args["query"]:
        where.append("(actor LIKE ? OR action LIKE ? OR detail LIKE ?)")
        parameters += [f"%{args['query']}%"] * 3
    if args["failed"]:
        where.append("ok = 0")
    rows = get_db().execute(
        f"SELECT * FROM activity {'WHERE ' + ' AND '.join(where) if where else ''} "
        "ORDER BY id DESC LIMIT ? OFFSET ?",
        (*parameters, args["limit"] + 1, args["offset"]),
    ).fetchall()
    items = [
        {"at": _iso(row["created_at"]), "who": row["actor"], "what": row["action"],
         "detail": scrub(row["detail"], 500), "ok": bool(row["ok"])}
        for row in rows[:args["limit"]]
    ]
    page = {"offset": args["offset"], "items": items}
    if len(rows) > args["limit"]:
        page["next_offset"] = args["offset"] + args["limit"]
    return page


# -- more to read: sources, domains, teams, an app's settings -------------------
def _person(row) -> str:
    return row["display_name"] or row["email"] or row["username"]


def _source_view(row) -> dict:
    return {
        "id": row["id"], "name": row["name"], "address": scrub(row["url"], 300), "branch": row["branch"] or None,
        "status": row["status"], "error": scrub(row["error"], 500) if row["error"] else None,
        "commit": row["current_commit"], "update_state": row["update_state"],
        "update_error": scrub(row["update_error"], 500) if row["update_error"] else None,
        "pending_commit": row["pending_commit"],
        "updates": "installed automatically" if row["update_mode"] == "auto" else "wait for approval",
        "checked_every_minutes": row["auto_refresh_minutes"], "last_checked_at": _iso(row["last_checked_at"]),
        "last_update_at": _iso(row["last_update_at"]), "yours": row["user_id"] == g.user["id"],
    }


def list_sources(args):
    from .access_control import RESOURCE_MANAGE_ALL, RESOURCE_VIEW_ALL, has_permission

    database = get_db()
    show_all = has_permission(RESOURCE_VIEW_ALL) or has_permission(RESOURCE_MANAGE_ALL)
    rows = database.execute(
        f"""
        SELECT repositories.*, users.display_name, users.email, users.username
        FROM repositories JOIN users ON users.id = repositories.user_id
        {"" if show_all else "WHERE repositories.user_id = ?"}
        ORDER BY repositories.created_at DESC, repositories.id DESC
        """,
        () if show_all else (g.user["id"],),
    ).fetchall()
    used_by: dict[int, list] = {}
    for site in database.execute("SELECT id, name, kind, status, repository_id FROM sites ORDER BY name"):
        used_by.setdefault(site["repository_id"], []).append(
            {"id": site["id"], "name": site["name"], "kind": site["kind"], "status": site["status"]})
    items = [{**_source_view(row), "owner": _person(row), "sites": used_by.get(row["id"], [])} for row in rows]
    return _page(items, args["offset"], args["limit"])


SOURCE = {
    "source_id": {"type": "integer", "minimum": 1, "maximum": 2**31, "required": True,
                  "description": "The source's id (see list_sources)"},
}


def _domains() -> list[dict]:
    from .domains import available_domains

    return [
        {"id": row["id"], "name": row["name"], "default": bool(row["is_default"]),
         "yours": row["owner_user_id"] == g.user["id"], "shared": row["owner_user_id"] is None,
         "root_used_by": row["root_site_name"]}
        for row in available_domains(get_db())
    ]


def get_source(args):
    from .deployments import deploy_options, owned_repository

    repository = owned_repository(args["source_id"], manage=True)
    _sites_found, _apps_found, choices, _recommended, _name = deploy_options(repository)
    return {
        **_source_view(repository),
        "can_deploy": [
            {"kind": choice["kind"], "folder": choice["folder"], "suggested_name": choice["name"],
             "suggested_subdomain": choice["slug"],
             "cannot_deploy_because": scrub(choice["blocked"], 300) if choice["blocked"] else None}
            for choice in choices
        ],
        "domains": _domains(),
        "sites": [
            {"id": row["id"], "name": row["name"], "kind": row["kind"], "status": row["status"],
             "folder": row["folder"]}
            for row in get_db().execute(
                "SELECT id, name, kind, status, folder FROM sites WHERE repository_id = ? ORDER BY name",
                (repository["id"],))
        ],
    }


def list_domains(_args):
    from . import own_domains

    database = get_db()
    own = database.execute(
        "SELECT * FROM domains WHERE owner_user_id = ? ORDER BY name COLLATE NOCASE", (g.user["id"],)
    ).fetchall()
    return {
        "for_new_sites": _domains(),
        "your_own": [
            {"id": row["id"], "name": row["name"], "verified": bool(row["verified_at"]),
             "prove_with_txt_record": None if row["verified_at"] else own_domains.record(row),
             "verify_by": None if row["verified_at"] else own_domains.verify_deadline(row),
             "last_check_said": scrub(row["verify_error"], 300) if row["verify_error"] else None,
             "sites": [site["name"] for site in own_domains.affected_sites(database, row["id"])]}
            for row in own
        ],
    }


def list_teams(_args):
    from .sharing import teams_for

    return {"teams": [
        {"id": team["id"], "name": team["name"], "yours": team["owns"], "owner": team["owner"],
         "member_count": team["member_count"],
         "members": [{"user_id": member["id"], "name": _person(member), "email": member["email"]}
                     for member in team["members"]]}
        for team in teams_for(get_db(), g.user["id"])
    ]}


SITE = {
    "site_id": {"type": "integer", "minimum": 1, "maximum": 2**31, "required": True,
                "description": "The site's or app's id (see list_sites)"},
}


def _app(site_id):
    from .deployments import owned_site

    site = owned_site(site_id, manage=True)
    if site["kind"] != "app":
        raise ToolError(f"{site['name']} is a website, not an app: it has no variables or resource limits.")
    return site


def _stored_variables(site) -> dict:
    from . import apps as app_support

    try:
        return app_support.decrypt_env(site["app_env"], current_app.config["SECRET_KEY"])
    except app_support.AppError as error:
        raise ToolError(f"The saved variables can't be read: {scrub(str(error), 300)}") from error


def get_app_settings(args):
    from . import app_limits
    from .deployments import app_manifest

    site = _app(args["site_id"])
    manifest, manifest_error = app_manifest(site)
    stored = _stored_variables(site)
    config = current_app.config
    owner = app_limits.owner_caps(get_db(), site["user_id"], config)
    return {
        "id": site["id"], "name": site["name"], "status": site["status"],
        "manifest_error": scrub(manifest_error, 300) if manifest_error else None,
        "variables": [
            {"name": variable["name"], "description": variable["description"], "required": variable["required"],
             "secret": variable["secret"], "default": None if variable["secret"] else variable["default"],
             "choices": variable["choices"], "is_set": bool(stored.get(variable["name"])),
             # A secret's value is never returned, only whether it is set.
             "value": None if variable["secret"] else stored.get(variable["name"])}
            for variable in (manifest["env"] if manifest else [])
        ],
        "resources": {
            "memory_mb": site["app_memory_mb"], "cpus": site["app_cpus"], "pids": site["app_pids"],
            "note": "null means the default",
            "defaults": app_limits.defaults(config, manifest["memory_mb"] if manifest else None, owner),
            "most_allowed": app_limits.caps(config, bool(g.user["is_admin"]), owner),
        },
    }


# -- changes: each runs the dashboard's own action for this person ---------------
@bp.after_app_request
def _note_outcome(response):
    """For an action run by _act: keep the messages the dashboard would show."""
    acting = connector_request()
    if acting is not None:
        shown = getattr(request_ctx, "flashes", None) or session.get("_flashes") or []
        acting["shown"] = [(str(category), str(message)) for category, message in shown]
    return response


REFUSALS = {
    400: "That was refused: something in it isn't valid.",
    403: "You aren't allowed to do that on this server.",
    404: "Not found, or not yours to change.",
    429: "Too many tries. Wait a minute.",
}


def _act(endpoint, form=None, **values) -> dict:
    """Run a dashboard action (a POST to one of its own addresses) as this
    person and answer {"ok", "message", "went_to"}. The action runs in a
    request of its own, with nothing shared with this one."""
    app = current_app._get_current_object()
    acting = {"user_id": g.user["id"], "client": g.mcp_connection["client_name"]}
    path = url_for(endpoint, **values)
    overrides = {CONNECTOR_ENVIRON: acting, "REMOTE_ADDR": request.remote_addr or "127.0.0.1"}
    base_url = request.host_url
    get_db().commit()  # nothing of this request may hold the database while the action writes

    def run():
        return app.test_client(use_cookies=False).post(
            path, data=form or {}, base_url=base_url, environ_overrides=overrides)

    response = contextvars.Context().run(run)
    shown = acting.get("shown", [])
    message = scrub(" ".join(text for _category, text in shown), 1500)
    if response.status_code >= 400 or any(category == "error" for category, _text in shown):
        raise ToolError(message or REFUSALS.get(response.status_code, f"That failed ({response.status_code})."))
    return {"ok": True, "message": message or "Done.", "went_to": response.headers.get("Location") or ""}


def _new_id(outcome, pattern):
    found = re.search(pattern, outcome.pop("went_to", ""))
    return int(found.group(1)) if found else None


def _done(outcome) -> dict:
    outcome.pop("went_to", None)
    return outcome


def _switch(value) -> dict:
    return {"on": "on"} if value else {}


CONTROL_SITE = {**SITE, "action": {"type": "string", "enum": ["start", "stop", "restart"], "required": True,
                                   "description": "What to do"}}


def control_site(args):
    return _done(_act(f"deployments.{args['action']}_site", site_id=args["site_id"]))


DELETE_SITE = {**SITE, "delete_data": {"type": "boolean", "default": False,
                                       "description": "For an app: also delete what it stored in /data"}}


def delete_site(args):
    return _done(_act("deployments.delete_site", {"delete_data": "on"} if args["delete_data"] else {},
                      site_id=args["site_id"]))


UPDATE_SITE = {
    **SITE,
    "name": {"type": "string", "maxLength": 80, "description": "A new name"},
    "subdomain": {"type": "string", "maxLength": 63, "description": "A new subdomain (its address changes)"},
    "domain_id": {"type": "integer", "minimum": 1, "maximum": 2**31,
                  "description": "Move it to this domain (see list_domains)"},
    "at_domain_root": {"type": "boolean", "description": "true: answer at the domain itself, no subdomain"},
    "folder": {"type": "string", "maxLength": 500, "description": "Websites: the folder of the source to serve"},
    "single_page_app": {"type": "boolean",
                        "description": "Websites: answer unknown paths with the index page (for a single-page app)"},
}


def update_site(args):
    from .deployments import owned_site
    from .domains import site_domain_bindings

    site = owned_site(args["site_id"], manage=True)
    if any(not binding["is_primary"] for binding in site_domain_bindings(get_db(), site)):
        raise ToolError(f"{site['name']} also answers at extra addresses, which only the dashboard can keep "
                        "while its settings change. Change it there (the site's Settings page).")
    at_root = bool(site["use_domain_root"]) if args["at_domain_root"] is None else args["at_domain_root"]
    spa = bool(site["spa_fallback"]) if args["single_page_app"] is None else args["single_page_app"]
    form = {
        "name": args["name"] or site["name"], "slug": args["subdomain"] or "",
        "folder": args["folder"] or site["folder"], "port": str(site["port"]),
        "hosting_mode": "root" if at_root else "subdomain",
        **({"spa_fallback": "on"} if spa else {}),
        # Always sent, as the Settings page does: left out, a site with no
        # public domain (internal port only) would be put on the default one.
        "domain_id": str(args["domain_id"] or site["domain_id"] or ""),
    }
    return _done(_act("deployments.site_settings", form, site_id=site["id"]))


SET_APP_VARIABLES = {
    **SITE,
    "set": {"type": "object", "description": "Variable name → new value (names: get_app_settings)"},
    "remove": {"type": "array", "description": "Names of variables to clear"},
}


def set_app_variables(args):
    from .deployments import app_manifest

    site = _app(args["site_id"])
    manifest, manifest_error = app_manifest(site)
    if not manifest:
        raise ToolError(f"This app's webmanager.json can't be read: {scrub(manifest_error, 300)}")
    new, remove = args["set"] or {}, set(args["remove"] or [])
    if not new and not remove:
        raise ToolError("Give set (name → value) or remove (names).")
    known = {variable["name"]: variable for variable in manifest["env"]}
    unknown = sorted((set(new) | remove) - set(known))
    if unknown:
        raise ToolError(f"This app has no variable called {', '.join(unknown)}. It has: {', '.join(known)}.")
    stored = _stored_variables(site)
    form = {}
    for name, variable in known.items():
        if name in remove:
            form[f"clear_{name}"] = "on"  # a secret; anything else is cleared by its empty value
        elif name in new:
            form[f"var_{name}"] = new[name]
        elif not variable["secret"]:
            form[f"var_{name}"] = stored.get(name, "")  # a secret left empty keeps its saved value
    return _done(_act("deployments.app_variables", form, site_id=site["id"]))


SET_APP_RESOURCES = {
    **SITE,
    "memory_mb": {"type": "integer", "minimum": 1, "maximum": 1_048_576, "description": "Memory limit in MB"},
    "cpus": {"type": "number", "minimum": 0.01, "maximum": 1024, "description": "CPU limit (1 = one core)"},
    "pids": {"type": "integer", "minimum": 1, "maximum": 4_194_304, "description": "Most processes"},
    "reset": {"type": "boolean", "default": False, "description": "true: back to the defaults"},
}


def set_app_resources(args):
    site = _app(args["site_id"])
    if args["reset"]:
        return _done(_act("deployments.app_resources", {"reset": "1"}, site_id=site["id"]))
    if args["memory_mb"] is None and args["cpus"] is None and args["pids"] is None:
        raise ToolError("Give memory_mb, cpus or pids, or reset.")
    form = {}
    for key, column in (("memory_mb", "app_memory_mb"), ("cpus", "app_cpus"), ("pids", "app_pids")):
        value = site[column] if args[key] is None else args[key]
        form[key] = "" if value is None else f"{value:g}"
    return _done(_act("deployments.app_resources", form, site_id=site["id"]))


SHARE_SITE = {
    **SITE,
    "email": {"type": "string", "maxLength": 254, "description": "Share with the person who has this email, or"},
    "team_id": {"type": "integer", "minimum": 1, "maximum": 2**31, "description": "with this team (see list_teams)"},
    "can": {"type": "string", "enum": ["view", "manage"], "default": "view",
            "description": "view: see it. manage: also start, stop, update and change it"},
}


def share_site(args):
    if bool(args["email"]) == bool(args["team_id"]):
        raise ToolError("Give either email or team_id.")
    form = {"role": "operator" if args["can"] == "manage" else "viewer"}
    form.update({"email": args["email"]} if args["email"] else {"team_id": str(args["team_id"])})
    return _done(_act("sharing.add_share", form, site_id=args["site_id"]))


UNSHARE_SITE = {**SITE, "share_id": {"type": "integer", "minimum": 1, "maximum": 2**31, "required": True,
                                     "description": "Which share (shared_with of get_site)"}}


def unshare_site(args):
    return _done(_act("sharing.remove_share", site_id=args["site_id"], share_id=args["share_id"]))


ADD_SOURCE = {
    "address": {"type": "string", "maxLength": 500, "required": True,
                "description": "The Git repository's https address, e.g. https://github.com/you/site"},
    "branch": {"type": "string", "maxLength": 200, "description": "Branch (default: the repository's own)"},
}


def add_source(args):
    outcome = _act("deployments.inspect_repository",
                   {"repository_url": args["address"], "branch": args["branch"] or ""})
    source_id = _new_id(outcome, r"/repositories/(\d+)/select")
    if source_id is None:
        return outcome
    return {**outcome, "message": outcome["message"] if outcome["message"] != "Done." else "Source added.",
            "source": get_source({"source_id": source_id})}


DEPLOY = {
    **SOURCE,
    "kind": {"type": "string", "enum": ["site", "app"], "required": True,
             "description": "site: a website from a folder with an index page. app: a container from a Dockerfile"},
    "folder": {"type": "string", "maxLength": 500, "required": True,
               "description": "Which folder of the source (can_deploy of get_source; . is the top)"},
    "name": {"type": "string", "maxLength": 80, "required": True, "description": "What to call it"},
    "subdomain": {"type": "string", "maxLength": 63, "description": "Default: made from the name"},
    "domain_id": {"type": "integer", "minimum": 1, "maximum": 2**31,
                  "description": "Which domain (domains of get_source). Default: the server's default domain"},
    "at_domain_root": {"type": "boolean", "default": False,
                       "description": "true: answer at the domain itself, no subdomain"},
    "single_page_app": {"type": "boolean", "default": False,
                        "description": "Websites: answer unknown paths with the index page"},
}


def deploy(args):
    form = {
        "choice": f"{args['kind']}:{args['folder']}", "site_name": args["name"], "slug": args["subdomain"] or "",
        "domain_id": str(args["domain_id"] or ""),
        **({"use_domain_root": "on"} if args["at_domain_root"] else {}),
        **({"spa_fallback": "on"} if args["single_page_app"] else {}),
    }
    before = {row["id"] for row in get_db().execute(
        "SELECT id FROM sites WHERE repository_id = ?", (args["source_id"],))}
    outcome = _act("deployments.deploy_choice", form, repository_id=args["source_id"])
    went_to = outcome.pop("went_to", "")
    if re.search(r"/repositories/\d+/select", went_to):
        raise ToolError(outcome["message"] if outcome["message"] != "Done." else "That could not be deployed.")
    made = [row["id"] for row in get_db().execute(
        "SELECT id FROM sites WHERE repository_id = ? ORDER BY id", (args["source_id"],)) if row["id"] not in before]
    return {**outcome, "site_id": made[-1] if made else None}


UPDATE_SOURCE = {
    **SOURCE,
    "action": {"type": "string", "enum": ["check", "approve", "discard", "force"], "required": True,
               "description": "check: look for a new commit (and install it if updates are automatic). approve: "
                              "install the update that is waiting. discard: drop it. force: install the latest "
                              "commit even though the safety checks refused it"},
}
_SOURCE_ACTIONS = {
    "check": "deployments.refresh_repository", "approve": "deployments.approve_repository_update",
    "discard": "deployments.discard_repository_update", "force": "deployments.force_repository_update",
}


def update_source(args):
    return _done(_act(_SOURCE_ACTIONS[args["action"]], repository_id=args["source_id"]))


CHANGE_SOURCE_ADDRESS = {
    **SOURCE,
    "address": {"type": "string", "maxLength": 500, "required": True,
                "description": "The repository's new https address, e.g. https://github.com/new-owner/site"},
    "branch": {"type": "string", "maxLength": 200,
               "description": "A new branch. Leave it out to keep the current one"},
}


def change_source_address(args):
    form = {"repository_url": args["address"]}
    if args["branch"] is not None:
        form["branch"] = args["branch"]
    outcome = _done(_act("deployments.change_repository_address", form, repository_id=args["source_id"]))
    from .deployments import owned_repository

    return {**outcome, "source": _source_view(owned_repository(args["source_id"], manage=True))}


SET_SOURCE_UPDATES = {
    **SOURCE,
    "updates": {"type": "string", "enum": ["approval", "automatic"], "required": True,
                "description": "approval: wait for someone to approve each update. automatic: install them"},
    "every": {"type": "integer", "minimum": 1, "maximum": 100_000,
              "description": "automatic: how often to look, in the unit below"},
    "unit": {"type": "string", "enum": ["minutes", "hours", "days"], "default": "minutes"},
}


def set_source_updates(args):
    form = {"update_mode": "approval"}
    if args["updates"] == "automatic":
        if args["every"] is None:
            raise ToolError("Say how often with every (and unit).")
        form = {"update_mode": "auto", "auto_update_every": str(args["every"]), "auto_update_unit": args["unit"]}
    return _done(_act("deployments.schedule_repository_refresh", form, repository_id=args["source_id"]))


def delete_source(args):
    return _done(_act("deployments.delete_repository", repository_id=args["source_id"]))


DOMAIN = {"domain_id": {"type": "integer", "minimum": 1, "maximum": 2**31, "required": True,
                        "description": "The domain's id (see list_domains)"}}
ADD_OWN_DOMAIN = {"domain": {"type": "string", "maxLength": 253, "required": True,
                             "description": "A domain the person owns, e.g. example.com"}}


def add_own_domain(args):
    outcome = _done(_act("deployments.add_own_domain", {"domain": args["domain"]}))
    return {**outcome, "your_own": list_domains({})["your_own"]}


def verify_own_domain(args):
    return _done(_act("deployments.verify_own_domain", domain_id=args["domain_id"]))


def remove_own_domain(args):
    return _done(_act("deployments.remove_own_domain", domain_id=args["domain_id"]))


TEAM = {"team_id": {"type": "integer", "minimum": 1, "maximum": 2**31, "required": True,
                    "description": "The team's id (see list_teams)"}}
TEAM_NAME = {"name": {"type": "string", "maxLength": 80, "required": True, "description": "The team's name"}}
TEAM_MEMBER = {**TEAM, "email": {"type": "string", "maxLength": 254, "required": True,
                                 "description": "The email of someone who has an account here"}}
TEAM_REMOVE = {**TEAM, "user_id": {"type": "integer", "minimum": 1, "maximum": 2**31, "required": True,
                                   "description": "Who (user_id in list_teams)"}}


def create_team(args):
    return _done(_act("sharing.create_team", {"name": args["name"]}))


def rename_team(args):
    return _done(_act("sharing.rename_team", {"name": args["name"]}, team_id=args["team_id"]))


def delete_team(args):
    return _done(_act("sharing.delete_team", team_id=args["team_id"]))


def add_team_member(args):
    return _done(_act("sharing.add_member", {"email": args["email"]}, team_id=args["team_id"]))


def remove_team_member(args):
    return _done(_act("sharing.remove_member", team_id=args["team_id"], user_id=args["user_id"]))


# Super admin only (the dashboard's actions check it again).
def create_backup(_args):
    return _done(_act("admin.create_backup"))


def check_for_update(_args):
    return _done(_act("admin.check_program_update"))


def install_update(_args):
    from .update_status import read_update_status

    status = read_update_status()
    if not status.get("update_available") or not status.get("available_commit"):
        raise ToolError("No WebManager update is waiting. check_for_update looks for one.")
    return _done(_act("admin.install_program_update", {"commit": status["available_commit"]}))


ON_OFF = {"enabled": {"type": "boolean", "required": True, "description": "true: on. false: off"}}


def set_auto_update(args):
    return _done(_act("admin.set_program_auto_install", {"enabled": "1" if args["enabled"] else "0"}))


def set_app_hosting(args):
    return _done(_act("admin.set_app_hosting", {"enabled": "1" if args["enabled"] else "0"}))


def check_all_sources(_args):
    return _done(_act("admin.check_all_sources"))


SYNC = {"what": {"type": "string", "enum": ["settings", "data"], "default": "settings",
                 "description": "settings: accounts, sites and settings. data: the sites' files and app data"}}


def sync_from_primary(args):
    return _done(_act("admin.sync_data_replication" if args["what"] == "data" else "admin.sync_replication"))


SERVER = {"address": {"type": "string", "maxLength": 300, "required": True,
                      "description": "The other server's address (servers of get_server)"}}
CONTROL_SERVER = {**SERVER, "action": {
    "type": "string", "required": True,
    "enum": ["update", "apps_on", "apps_off", "auto_updates_on", "auto_updates_off", "sync_now"],
    "description": "update: bring it to this server's WebManager version. The others change that setting there"}}


def control_other_server(args):
    if args["action"] == "update":
        return _done(_act("admin.update_server", {"url": args["address"]}))
    return _done(_act("admin.control_server", {"url": args["address"], "action": args["action"]}))


ADD_DOMAIN = {
    "name": {"type": "string", "maxLength": 253, "required": True, "description": "The domain, e.g. example.com"},
    "make_default": {"type": "boolean", "default": False, "description": "true: new sites use it by default"},
}


def add_domain(args):
    return _done(_act("admin.create_domain", {"name": args["name"], **(
        {"is_default": "on"} if args["make_default"] else {})}))


def remove_domain(args):
    return _done(_act("admin.delete_domain", domain_id=args["domain_id"]))


def set_default_domain(args):
    return _done(_act("admin.set_default_domain", domain_id=args["domain_id"]))


PAGED = {"limit": LIMIT, "offset": OFFSET}
# (name, description, arguments, function): what can be read.
TOOLS = [
    ("get_overview", "Start here. Who you are connected as, whether this connection may change things, how "
     "many sites and apps you can see, by status, the ones that need attention and (super admin) the server "
     "at a glance.", {}, get_overview),
    ("list_sites", "The websites and apps you can see: id, name, status, addresses, whether each answers, "
     "30-day uptime and what is wrong with it, if anything.", LIST_SITES, list_sites),
    ("get_site", "Everything about one site or app: status, addresses, last error, its source (repository, "
     "branch, commit, update state), the app's container and limits, who it is shared with, and uptime per "
     "day for two weeks.", GET_SITE, get_site),
    ("list_sources", "The sources (Git repositories) sites and apps are deployed from: address, branch, "
     "commit, whether an update is waiting or failed, and which sites use each.", PAGED, list_sources),
    ("get_source", "One source: what in it can be deployed (website folders and apps, with a suggested name "
     "and subdomain for each), the domains a new site can use, and the sites it already feeds.",
     SOURCE, get_source),
    ("get_app_settings", "An app's variables (names, which are required or secret, the values that aren't "
     "secret) and its memory, CPU and process limits.", SITE, get_app_settings),
    ("list_domains", "The domains new sites can use, and your own domains with the DNS record that proves "
     "each one that isn't verified yet.", {}, list_domains),
    ("list_teams", "Your teams (with their people) and the teams you are in.", {}, list_teams),
    ("get_server", "Super admin only. The server itself: role (primary or replica), version and update state, "
     "CPU, memory and disk, replication, failover, the other servers in its group, hosting and backups.",
     {}, get_server),
    ("get_health", "Super admin only. Every health check of the server with its result and detail "
     "(checked every 5 minutes).", {}, get_health),
    ("list_backups", "Super admin only. This server's backups, newest first, and the last backup failure.",
     PAGED, list_backups),
    ("list_activity", "What was done on the server, newest first: who, what, when and whether it worked. "
     "Everyone's for a super admin, else only your own.", LIST_ACTIVITY, list_activity),
]
# (name, description, arguments, function, deletes something): what can be
# changed, for a connection approved with "Let it make changes too".
CHANGES = [
    ("control_site", "Start, stop or restart a site or app.", CONTROL_SITE, control_site, False),
    ("deploy", "Put a new website or app online from a source. See get_source first for what it holds.",
     DEPLOY, deploy, False),
    ("update_site", "Change a site's name, subdomain, domain or served folder. What you leave out stays.",
     UPDATE_SITE, update_site, False),
    ("delete_site", "Delete a site or app for good. It goes offline at once; this can't be undone.",
     DELETE_SITE, delete_site, True),
    ("set_app_variables", "Set or clear an app's variables; the others stay. A running app restarts with "
     "the new values.", SET_APP_VARIABLES, set_app_variables, False),
    ("set_app_resources", "Change an app's memory, CPU and process limits, or put them back to the defaults.",
     SET_APP_RESOURCES, set_app_resources, False),
    ("share_site", "Share a site with a person (by email) or a team, to view or to manage. Sharing again "
     "changes what they can do.", SHARE_SITE, share_site, False),
    ("unshare_site", "Stop sharing a site with a person or team.", UNSHARE_SITE, unshare_site, True),
    ("add_source", "Add a Git repository as a source (it is cloned now) and see what in it can be deployed.",
     ADD_SOURCE, add_source, False),
    ("update_source", "Look for a source's new commit, or approve, discard or force the update that is "
     "waiting. Its sites and apps get the new version.", UPDATE_SOURCE, update_source, False),
    ("change_source_address", "Point a source at its repository's new address after the repository moved "
     "(to another account or organisation) or was renamed. Its sites, domains, settings and history stay; "
     "the new address is tested first and nothing changes if this server can't read it.",
     CHANGE_SOURCE_ADDRESS, change_source_address, False),
    ("set_source_updates", "Choose whether a source's updates wait for approval or install by themselves, "
     "and how often.", SET_SOURCE_UPDATES, set_source_updates, False),
    ("delete_source", "Delete a source and every site and app deployed from it. This can't be undone.",
     SOURCE, delete_source, True),
    ("add_own_domain", "Add a domain of your own. It must be proved with the DNS record in the answer "
     "before sites can use it.", ADD_OWN_DOMAIN, add_own_domain, False),
    ("verify_own_domain", "Check the DNS record that proves one of your own domains.", DOMAIN,
     verify_own_domain, False),
    ("remove_own_domain", "Remove one of your own domains. Sites on it move to another address.", DOMAIN,
     remove_own_domain, True),
    ("create_team", "Make a team to share sites with.", TEAM_NAME, create_team, False),
    ("rename_team", "Rename one of your teams.", {**TEAM, **TEAM_NAME}, rename_team, False),
    ("delete_team", "Delete one of your teams. Sites shared with it aren't shared with its people any more.",
     TEAM, delete_team, True),
    ("add_team_member", "Add someone to one of your teams by email.", TEAM_MEMBER, add_team_member, False),
    ("remove_team_member", "Remove someone from one of your teams, or leave a team yourself.", TEAM_REMOVE,
     remove_team_member, True),
    ("create_backup", "Super admin only. Make a backup of the server now.", {}, create_backup, False),
    ("check_for_update", "Super admin only. Look for a new WebManager version now.", {}, check_for_update, False),
    ("install_update", "Super admin only. Approve the WebManager update that is waiting: the server tests it, "
     "backs up, installs it and restarts (connections drop for a moment).", {}, install_update, False),
    ("set_auto_update", "Super admin only. Turn installing WebManager updates by itself on or off.", ON_OFF,
     set_auto_update, False),
    ("set_app_hosting", "Super admin only. Turn app hosting (containers) on or off on this server; "
     "WebManager restarts.", ON_OFF, set_app_hosting, False),
    ("check_all_sources", "Super admin only. Look for updates of every source now.", {}, check_all_sources,
     False),
    ("sync_from_primary", "Super admin only, on a replica. Copy the primary's settings or data now.", SYNC,
     sync_from_primary, False),
    ("control_other_server", "Super admin only. Update another server of the group to this one's version, "
     "or change a setting there.", CONTROL_SERVER, control_other_server, False),
    ("add_domain", "Super admin only. Add a shared domain for everyone's sites.", ADD_DOMAIN, add_domain, False),
    ("remove_domain", "Super admin only. Remove a shared domain. Refused while sites still use it.", DOMAIN,
     remove_domain, True),
    ("set_default_domain", "Super admin only. Make a shared domain the one new sites use by default.", DOMAIN,
     set_default_domain, False),
]
_BY_NAME = {name: (spec, run) for name, _description, spec, run in TOOLS}
_CHANGES = {name: (spec, run) for name, _description, spec, run, _deletes in CHANGES}


def tool_list(can_change: bool) -> list[dict]:
    listed = [
        {
            "name": name,
            "description": description,
            "inputSchema": _schema(spec),
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
                            "openWorldHint": False},
        }
        for name, description, spec, _run in TOOLS
    ]
    if can_change:
        listed += [
            {
                "name": name,
                "description": description,
                "inputSchema": _schema(spec),
                "annotations": {"readOnlyHint": False, "destructiveHint": deletes, "idempotentHint": False,
                                "openWorldHint": False},
            }
            for name, description, spec, _run, deletes in CHANGES
        ]
    return listed


def message_changes_something(message) -> bool:
    """Whether a JSON-RPC message sent to /mcp can change anything: only a call
    of one of the change tools. A replica that relayed anything else to the
    primary has nothing new to fetch afterwards."""
    if not isinstance(message, dict) or message.get("method") != "tools/call":
        return False
    params = message.get("params")
    return isinstance(params, dict) and params.get("name") in _CHANGES


def call_tool(name, supplied) -> dict:
    started = time.monotonic()
    failed = False
    known = name in _BY_NAME or name in _CHANGES
    if not known:
        failed, text = True, f"Unknown tool: {str(name)[:80]}"
    elif name in _CHANGES and not g.mcp_connection["can_change"]:
        failed, text = True, READ_ONLY
    else:
        spec, run = _BY_NAME.get(name) or _CHANGES[name]
        try:
            text = json.dumps(run(_arguments(supplied, spec)), separators=(",", ":"))
        except ToolError as error:
            failed, text = True, str(error)
        except HTTPException as error:  # the dashboard's own "not yours" (404) and "not allowed" (403)
            failed, text = True, REFUSALS.get(error.code, "That was refused.")
        except Exception:  # noqa: BLE001 - the caller only learns that it failed
            current_app.logger.exception("Claude connector: %s failed", name)
            failed, text = True, "Internal error"
    current_app.logger.info(
        "Claude connector: %s for user %s via %r, %d ms%s", name if known else "unknown tool",
        g.user["id"], g.mcp_connection["client_name"], (time.monotonic() - started) * 1000,
        " (error)" if failed else "",
    )
    result = {"content": [{"type": "text", "text": text}]}
    if failed:
        result["isError"] = True
    return result


# -- the endpoint ---------------------------------------------------------------
def _answer(body, status=200, **headers):
    answer = jsonify(body)
    answer.status_code = status
    answer.headers["Cache-Control"] = "no-store"
    for key, value in headers.items():
        answer.headers[key.replace("_", "-")] = value
    return answer


def _rpc_error(request_id, code, message, status=200):
    return _answer({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}, status)


def _sign_in():
    """The connection and its person for this request, or the 401 to answer."""
    header = request.headers.get("Authorization", "")
    supplied = header[7:].strip() if header.startswith("Bearer ") else ""
    database = get_db()
    connection = mcp_oauth.verify(database, supplied) if supplied else None
    user = None
    if connection is not None and connection["resource"] in mcp_oauth.resource_ids():
        user = database.execute(
            """
            SELECT id, username, email, display_name, picture_url, is_admin, is_active, created_at, welcomed_at
            FROM users WHERE id = ? AND is_active = 1
            """,
            (connection["user_id"],),
        ).fetchone()
    if user is None:
        challenge = (
            f'Bearer realm="webmanager", resource_metadata="{mcp_oauth.base_url()}'
            '/.well-known/oauth-protected-resource", scope="read write"'
        )
        if supplied:
            challenge += ', error="invalid_token", error_description="The access token is invalid or expired"'
        return None, _answer(
            {"error": "invalid_token" if supplied else "unauthorized",
             "error_description": "Connect through OAuth: this address needs an access token issued by this server"},
            401, WWW_Authenticate=challenge,
        )
    from .auth import load_permissions

    g.user = user
    load_permissions(user["id"])
    g.mcp_connection = connection
    return connection, None


@bp.route("/mcp", methods=("GET", "POST", "DELETE"), strict_slashes=False)
def endpoint():
    if not mcp_oauth.enabled():
        abort(404)
    connection, refused = _sign_in()
    if refused is not None:
        return refused
    if request.method != "POST":
        return _answer({"error": "method_not_allowed",
                        "error_description": "This server is stateless: POST JSON-RPC to /mcp"}, 405, Allow="POST")
    if mcp_oauth.limiter("mcp", CALLS_PER_MINUTE).over(connection["grant_id"]):
        return _answer({"error": "too_many_requests",
                        "error_description": f"The limit is {CALLS_PER_MINUTE} calls a minute"}, 429,
                       Retry_After="60")
    message = request.get_json(silent=True)
    if message is None:
        return _rpc_error(None, -32700, "Parse error", 400)
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(
            message.get("method"), str):
        return _rpc_error(None, -32600, "Invalid request: one JSON-RPC 2.0 message per POST", 400)
    method, request_id = message["method"], message.get("id")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if "id" not in message:
        return "", 202  # a notification (notifications/initialized, cancelled): nothing to answer
    if method == "initialize":
        asked = params.get("protocolVersion")
        result = {
            "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "webmanager", "title": "WebManager", "version": version.VERSION},
            "instructions": INSTRUCTIONS + (CAN_CHANGE if connection["can_change"] else READ_ONLY),
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": tool_list(connection["can_change"])}
    elif method == "tools/call":
        result = call_tool(params.get("name"), params.get("arguments"))
    else:
        return _rpc_error(request_id, -32601, f"Method not found: {method[:80]}")
    return _answer({"jsonrpc": "2.0", "id": request_id, "result": result})
