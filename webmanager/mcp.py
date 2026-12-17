"""The Claude connector: a read-only MCP server at /mcp (Streamable HTTP,
stateless, one JSON answer per POST).

It only accepts access tokens issued by mcp_oauth.py; a signed-in session, the
status token and the peer token are not credentials for it. Every call acts
for the person who approved the connection and sees what they see on the
dashboard: their own sites and the ones shared with them, and the server
itself only for a super admin.

Nothing here changes anything. Never returned: app variables, repository
addresses, local paths, Nginx config, settings and tokens; every error text
goes through scrub() first (the same answer the status feed gives,
status_api.py).
"""

import json
import time

from flask import Blueprint, abort, current_app, g, jsonify, request

from . import mcp_oauth, version
from .db import get_db
from .redact import scrub

bp = Blueprint("mcp", __name__)

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
CALLS_PER_MINUTE = 120
INSTRUCTIONS = (
    "Read-only view of a WebManager server: the websites and apps it hosts for the person who connected "
    "(their own and the ones shared with them), each one's status, addresses, uptime, source and last error, "
    "and their recent activity. For a super admin also the server itself: version and updates, CPU, memory "
    "and disk, replication and failover, the other servers in its group, health checks and backups. "
    "Start with get_overview. Times are ISO 8601 (UTC), percentages are numbers 0-100. "
    "Nothing can be changed through these tools."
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
        if value in (None, ""):
            if rule.get("required"):
                raise ToolError(f"{key} is required")
            checked[key] = rule.get("default")
            continue
        if rule["type"] == "integer":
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
            value = str(value)[:200]
            if "enum" in rule and value not in rule["enum"]:
                raise ToolError(f"{key} must be one of: {', '.join(rule['enum'])}")
        checked[key] = value
    return checked


def _schema(spec) -> dict:
    schema = {
        "type": "object",
        "properties": {
            key: {name: value for name, value in rule.items() if name != "required"} for key, rule in spec.items()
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
    return {
        **site,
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


PAGED = {"limit": LIMIT, "offset": OFFSET}
TOOLS = [
    ("get_overview", "Start here. Who you are connected as, how many sites and apps you can see, by status, "
     "the ones that need attention and (super admin) the server at a glance.", {}, get_overview),
    ("list_sites", "The websites and apps you can see: id, name, status, addresses, whether each answers, "
     "30-day uptime and what is wrong with it, if anything.", LIST_SITES, list_sites),
    ("get_site", "Everything about one site or app: status, addresses, last error, its source (repository, "
     "branch, commit, update state), the app's container and limits, and uptime per day for two weeks.",
     GET_SITE, get_site),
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
_BY_NAME = {name: (spec, run) for name, _description, spec, run in TOOLS}


def tool_list() -> list[dict]:
    return [
        {
            "name": name,
            "description": description,
            "inputSchema": _schema(spec),
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
                            "openWorldHint": False},
        }
        for name, description, spec, _run in TOOLS
    ]


def call_tool(name, supplied) -> dict:
    started = time.monotonic()
    failed = False
    if name not in _BY_NAME:
        failed, text = True, f"Unknown tool: {str(name)[:80]}"
    else:
        spec, run = _BY_NAME[name]
        try:
            text = json.dumps(run(_arguments(supplied, spec)), separators=(",", ":"))
        except ToolError as error:
            failed, text = True, str(error)
        except Exception:  # noqa: BLE001 - the caller only learns that it failed
            current_app.logger.exception("Claude connector: %s failed", name)
            failed, text = True, "Internal error"
    current_app.logger.info(
        "Claude connector: %s for user %s via %r, %d ms%s", name if name in _BY_NAME else "unknown tool",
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
            '/.well-known/oauth-protected-resource", scope="read"'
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
            "instructions": INSTRUCTIONS,
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": tool_list()}
    elif method == "tools/call":
        result = call_tool(params.get("name"), params.get("arguments"))
    else:
        return _rpc_error(request_id, -32601, f"Method not found: {method[:80]}")
    return _answer({"jsonrpc": "2.0", "id": request_id, "result": result})
