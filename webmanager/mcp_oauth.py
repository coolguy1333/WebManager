"""Sign-in for the Claude connector (/mcp, see mcp.py): a small OAuth 2.1
authorization server. Claude registers itself (RFC 7591), the person signed in
to WebManager approves it on a page here, and Claude gets an access token
(1 hour) with a refresh token (30 days, replaced on every use).

Only public clients with PKCE (S256), and only redirect addresses on Claude's
own sites or on the person's own computer (loopback, what Claude Code uses),
plus anything listed in WEBMANAGER_MCP_REDIRECT_ALLOWLIST.

Everything is kept in the database, so a replica has it too and a connected
Claude keeps working after a failover. Codes and tokens are stored as SHA-256
hashes only: the database (or a backup of it) is not enough to use a
connection. A connection acts for the person who approved it and stops working
the moment their account is disabled or removed.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, url_for

from . import activity
from .db import get_db
from .security import login_required, validate_csrf

bp = Blueprint("mcp_oauth", __name__)

ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
CODE_TTL = 300
# A replaced refresh token keeps working this long: the answer to a refresh
# can get lost (a failover, the network), and Claude then retries with the
# token it still has.
REFRESH_GRACE = 120
MAX_CLIENTS = 200
UNUSED_CLIENT_TTL = 24 * 3600
SCOPES = ("read", "write", "offline_access")
DEFAULT_REDIRECTS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)
CHALLENGE_RE = re.compile(r"[A-Za-z0-9_-]{43,128}")
VERIFIER_RE = re.compile(r"[A-Za-z0-9._~-]{43,128}")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

SCHEMA = """
CREATE TABLE IF NOT EXISTS mcp_clients (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    redirect_uris TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS mcp_grants (
    id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES mcp_clients(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    resource TEXT NOT NULL,
    scope TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS mcp_codes (
    code_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES mcp_clients(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    redirect_uri TEXT NOT NULL,
    challenge TEXT NOT NULL,
    resource TEXT NOT NULL,
    scope TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    used_grant TEXT
);
CREATE TABLE IF NOT EXISTS mcp_tokens (
    token_hash TEXT PRIMARY KEY,
    grant_id TEXT NOT NULL REFERENCES mcp_grants(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS mcp_tokens_grant_idx ON mcp_tokens(grant_id);
"""


class OAuthError(Exception):
    """code: an RFC 6749 error code. redirect_uri: where to send the error
    (None: show it to the person, the client can't be trusted)."""

    def __init__(self, code, description, status=400, redirect_uri=None, state=None):
        super().__init__(description)
        self.code = code
        self.description = description
        self.status = status
        self.redirect_uri = redirect_uri
        self.state = state


def ensure_tables(database):
    database.executescript(SCHEMA)


def enabled() -> bool:
    return bool(current_app.config.get("MCP_ENABLED", True))


def _hash(value) -> str:
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def _token(prefix: str) -> str:
    return f"{prefix}_{secrets.token_urlsafe(32)}"


def _now() -> int:
    return int(time.time())


# -- addresses ---------------------------------------------------------------
def base_url() -> str:
    """The dashboard's public address (no trailing slash): the one this request
    came in on when it is a dashboard address, else the main one."""
    from .domains import dashboard_hostname, dashboard_hostnames

    host = request.host.lower()
    known = dashboard_hostnames(get_db())
    if known and host.split(":")[0] not in known:
        host = dashboard_hostname() or host
    scheme = urlsplit(current_app.config.get("GOOGLE_REDIRECT_URI") or "").scheme or request.scheme
    return f"{scheme}://{host}"


def resource_ids() -> list[str]:
    """What a client may send as RFC 8707 ``resource``: the /mcp address (the
    canonical one) or the dashboard itself."""
    base = base_url()
    return [f"{base}/mcp", f"{base}/mcp/", base, f"{base}/"]


def _loopback(uri: str):
    """(scheme, host, path, query) of a loopback redirect address, else None.
    The port is left out: a program on the person's computer picks a free one
    each time (RFC 8252 7.3)."""
    try:
        parts = urlsplit(uri)
        host = parts.hostname or ""
    except ValueError:
        return None
    if parts.scheme != "http" or parts.username or parts.fragment:
        return None
    if host not in ("localhost", "127.0.0.1", "::1"):
        return None
    return parts.scheme, host, parts.path, parts.query


def redirect_allowed(uri) -> bool:
    if not isinstance(uri, str) or len(uri) > 500 or CONTROL_RE.search(uri):
        return False
    extra = {
        item.strip() for item in (current_app.config.get("MCP_REDIRECT_ALLOWLIST") or "").split(",") if item.strip()
    }
    return uri in DEFAULT_REDIRECTS or uri in extra or _loopback(uri) is not None


def _redirect_registered(client, uri) -> bool:
    registered = json.loads(client["redirect_uris"])
    if uri in registered:
        return True
    wanted = _loopback(uri)
    return wanted is not None and any(_loopback(item) == wanted for item in registered)


def redirect_origin(uri: str) -> str:
    parts = urlsplit(uri)
    return f"{parts.scheme}://{parts.netloc}"


def _with_params(uri: str, params: dict) -> str:
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True)
    query += [(key, value) for key, value in params.items() if value not in (None, "")]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


# -- a small per-address limit -------------------------------------------------
class _Limiter:
    def __init__(self, per_minute):
        self.per_minute = per_minute
        self._hits: dict[str, list] = {}
        self._lock = threading.Lock()

    def over(self, key: str) -> bool:
        """Count one request; True when ``key`` is past its limit this minute."""
        now = time.monotonic()
        with self._lock:
            if len(self._hits) > 10_000:
                self._hits = {k: v for k, v in self._hits.items() if v[1] > now}
            entry = self._hits.get(key)
            if entry is None or entry[1] <= now:
                self._hits[key] = [1, now + 60]
                return False
            entry[0] += 1
            return entry[0] > self.per_minute


def limiter(name: str, per_minute: int) -> _Limiter:
    limits = current_app.extensions.setdefault("mcp_limits", {})
    if name not in limits:
        limits[name] = _Limiter(per_minute)
    return limits[name]


# -- state -------------------------------------------------------------------
def cleanup(database):
    """Drop what has expired. The caller commits."""
    now = _now()
    database.execute("DELETE FROM mcp_codes WHERE expires_at < ?", (now,))
    database.execute("DELETE FROM mcp_tokens WHERE expires_at < ?", (now,))
    database.execute(
        "DELETE FROM mcp_grants WHERE id NOT IN (SELECT grant_id FROM mcp_tokens WHERE kind = 'refresh')"
    )
    database.execute(
        """
        DELETE FROM mcp_clients WHERE created_at < ?
          AND id NOT IN (SELECT client_id FROM mcp_grants)
          AND id NOT IN (SELECT client_id FROM mcp_codes)
        """,
        (now - UNUSED_CLIENT_TTL,),
    )


def register_client(database, body) -> dict:
    if not isinstance(body, dict):
        raise OAuthError("invalid_client_metadata", "Expected a JSON object")
    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not 1 <= len(uris) <= 10:
        raise OAuthError("invalid_redirect_uri", "redirect_uris must list 1 to 10 addresses")
    for uri in uris:
        if not redirect_allowed(uri):
            raise OAuthError(
                "invalid_redirect_uri",
                f"Redirect address not allowed: {str(uri)[:200]} (see WEBMANAGER_MCP_REDIRECT_ALLOWLIST)",
            )
    if body.get("token_endpoint_auth_method") not in (None, "none"):
        raise OAuthError(
            "invalid_client_metadata", 'Only public clients are supported (token_endpoint_auth_method "none")'
        )
    grant_types = body.get("grant_types") or []
    if not isinstance(grant_types, list) or any(
        item not in ("authorization_code", "refresh_token") for item in grant_types
    ):
        raise OAuthError("invalid_client_metadata", "Only authorization_code and refresh_token are supported")
    cleanup(database)
    # Anyone may register (Claude has to, before anyone signs in), so a full
    # table must not lock new connections out: the oldest client nobody
    # approved makes room. Only when every client is in use is one refused.
    if database.execute("SELECT COUNT(*) FROM mcp_clients").fetchone()[0] >= MAX_CLIENTS:
        spare = database.execute(
            "SELECT id FROM mcp_clients WHERE id NOT IN (SELECT client_id FROM mcp_grants) ORDER BY created_at LIMIT 1"
        ).fetchone()
        if spare is None:
            raise OAuthError("invalid_client_metadata", "Too many registered clients", 429)
        database.execute("DELETE FROM mcp_clients WHERE id = ?", (spare["id"],))
    client_id = f"wmc_{secrets.token_hex(16)}"
    name = CONTROL_RE.sub("", str(body.get("client_name") or "")).strip()[:100] or "Unnamed client"
    uris = list(dict.fromkeys(uris))
    now = _now()
    database.execute(
        "INSERT INTO mcp_clients (id, name, redirect_uris, created_at) VALUES (?, ?, ?, ?)",
        (client_id, name, json.dumps(uris), now),
    )
    database.commit()
    return {
        "client_id": client_id,
        "client_id_issued_at": now,
        "client_name": name,
        "redirect_uris": uris,
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": " ".join(SCOPES),
    }


def _client(database, client_id):
    if not isinstance(client_id, str) or not client_id:
        return None
    return database.execute("SELECT * FROM mcp_clients WHERE id = ?", (client_id,)).fetchone()


def _scope(requested) -> str:
    asked = [item for item in str(requested or "").split() if item in SCOPES]
    return " ".join(dict.fromkeys(["read", *asked]))


def _chosen_scope(requested, changes: bool) -> str:
    """What is granted: the person decides on the approval page whether Claude
    may change things ("write"), whatever the client asked for."""
    kept = [item for item in _scope(requested).split() if item != "write"]
    return " ".join(["read", *(["write"] if changes else []), *[item for item in kept if item != "read"]])


def can_change(scope) -> bool:
    return "write" in str(scope or "").split()


def check_authorize(database, params) -> dict:
    """The checked parameters of an authorization request (the page's address,
    or the hidden fields of its form)."""
    client = _client(database, params.get("client_id"))
    if client is None:
        raise OAuthError("invalid_client", "Unknown client. Remove the connector in Claude and add it again.")
    redirect_uri = params.get("redirect_uri") or ""
    if not redirect_allowed(redirect_uri) or not _redirect_registered(client, redirect_uri):
        raise OAuthError("invalid_request", "This redirect address isn't registered for the client.")
    state = params.get("state") or None

    def fail(code, description):
        raise OAuthError(code, description, redirect_uri=redirect_uri, state=state)

    if state and len(state) > 1000:
        state = None
        fail("invalid_request", "state is too long")
    if params.get("response_type") != "code":
        fail("unsupported_response_type", "response_type must be code")
    challenge = params.get("code_challenge") or ""
    if not challenge:
        fail("invalid_request", "PKCE is required: send code_challenge with code_challenge_method=S256")
    if params.get("code_challenge_method") != "S256":
        fail("invalid_request", "code_challenge_method must be S256")
    if not CHALLENGE_RE.fullmatch(challenge):
        fail("invalid_request", "Malformed code_challenge")
    resources = resource_ids()
    resource = params.get("resource") or ""
    if resource and resource not in resources:
        fail("invalid_target", "Unknown resource")
    return {
        "client_id": client["id"],
        "client_name": client["name"],
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "state": state,
        "scope": _scope(params.get("scope")),
        "resource": resource or resources[0],
    }


def issue_code(database, checked, user_id) -> str:
    code = _token("wm_code")
    database.execute(
        """
        INSERT INTO mcp_codes (code_hash, client_id, user_id, redirect_uri, challenge, resource, scope, expires_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (_hash(code), checked["client_id"], user_id, checked["redirect_uri"], checked["code_challenge"],
         checked["resource"], checked["scope"], _now() + CODE_TTL),
    )
    database.commit()
    return code


def _active_user(database, user_id):
    row = database.execute(
        "SELECT id, username, email, display_name, is_admin, is_active FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    return row if row is not None and row["is_active"] else None


def _issue_tokens(database, grant) -> dict:
    now = _now()
    access, refresh = _token("wm_at"), _token("wm_rt")
    database.execute(
        "INSERT INTO mcp_tokens (token_hash, grant_id, kind, expires_at) VALUES (?, ?, 'access', ?)",
        (_hash(access), grant["id"], now + ACCESS_TTL),
    )
    database.execute(
        "INSERT INTO mcp_tokens (token_hash, grant_id, kind, expires_at) VALUES (?, ?, 'refresh', ?)",
        (_hash(refresh), grant["id"], now + REFRESH_TTL),
    )
    database.commit()
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL,
        "refresh_token": refresh,
        "scope": grant["scope"],
    }


def exchange(database, params) -> dict:
    client = _client(database, params.get("client_id"))
    if client is None:
        raise OAuthError("invalid_client", "Unknown client", 401)
    grant_type = params.get("grant_type")
    if grant_type == "authorization_code":
        return _exchange_code(database, client, params)
    if grant_type == "refresh_token":
        return _refresh(database, client, params)
    raise OAuthError("unsupported_grant_type", "grant_type must be authorization_code or refresh_token")


def _exchange_code(database, client, params) -> dict:
    now = _now()
    key = _hash(params.get("code") or "")
    code = database.execute("SELECT * FROM mcp_codes WHERE code_hash = ?", (key,)).fetchone()
    if not params.get("code") or code is None or code["expires_at"] < now:
        raise OAuthError("invalid_grant", "Invalid or expired authorization code")
    if code["used_grant"]:
        # A code used twice may have been stolen: what its first use got is
        # taken back (RFC 6819 4.4.1.1).
        database.execute("DELETE FROM mcp_grants WHERE id = ?", (code["used_grant"],))
        database.execute("DELETE FROM mcp_codes WHERE code_hash = ?", (key,))
        database.commit()
        raise OAuthError("invalid_grant", "Authorization code was already used")
    if code["client_id"] != client["id"]:
        raise OAuthError("invalid_grant", "Code was issued to another client")
    if code["redirect_uri"] != (params.get("redirect_uri") or ""):
        raise OAuthError("invalid_grant", "redirect_uri does not match the authorization request")
    verifier = params.get("code_verifier") or ""
    if not VERIFIER_RE.fullmatch(verifier):
        raise OAuthError("invalid_grant", "Missing or malformed code_verifier (PKCE)")
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
    if not hmac.compare_digest(expected, code["challenge"]):
        raise OAuthError("invalid_grant", "code_verifier does not match code_challenge")
    resource = params.get("resource") or ""
    if resource and resource != code["resource"] and resource not in resource_ids():
        raise OAuthError("invalid_target", "resource does not match the authorization request")
    if _active_user(database, code["user_id"]) is None:
        raise OAuthError("invalid_grant", "This account can no longer sign in")
    grant_id = f"g{secrets.token_hex(8)}"
    database.execute(
        "INSERT INTO mcp_grants (id, client_id, user_id, resource, scope, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (grant_id, client["id"], code["user_id"], code["resource"], code["scope"], now),
    )
    database.execute("UPDATE mcp_codes SET used_grant = ? WHERE code_hash = ?", (grant_id, key))
    return _issue_tokens(database, {"id": grant_id, "scope": code["scope"]})


def _refresh(database, client, params) -> dict:
    now = _now()
    supplied = params.get("refresh_token") or ""
    row = database.execute(
        """
        SELECT mcp_grants.* FROM mcp_tokens JOIN mcp_grants ON mcp_grants.id = mcp_tokens.grant_id
        WHERE mcp_tokens.token_hash = ? AND mcp_tokens.kind = 'refresh' AND mcp_tokens.expires_at >= ?
        """,
        (_hash(supplied), now),
    ).fetchone()
    if not supplied or row is None:
        raise OAuthError("invalid_grant", "Invalid, expired or already used refresh token")
    if row["client_id"] != client["id"]:
        raise OAuthError("invalid_grant", "Refresh token was issued to another client")
    if _active_user(database, row["user_id"]) is None:
        database.execute("DELETE FROM mcp_grants WHERE id = ?", (row["id"],))
        database.commit()
        raise OAuthError("invalid_grant", "This account can no longer sign in")
    # Replaced on every use: the refresh tokens there are now stop working
    # after REFRESH_GRACE, then only the new one does.
    database.execute(
        "UPDATE mcp_tokens SET expires_at = ? WHERE grant_id = ? AND kind = 'refresh' AND expires_at > ?",
        (now + REFRESH_GRACE, row["id"], now + REFRESH_GRACE),
    )
    cleanup(database)
    return _issue_tokens(database, row)


def verify(database, access_token):
    """The connection behind a Bearer access token for /mcp: {"grant_id",
    "client_id", "client_name", "user_id", "resource", "scope", "can_change"}, or None."""
    if not isinstance(access_token, str) or not access_token.startswith("wm_at_"):
        return None
    row = database.execute(
        """
        SELECT mcp_grants.id AS grant_id, mcp_grants.client_id, mcp_grants.user_id, mcp_grants.resource,
               mcp_grants.scope, mcp_clients.name AS client_name
        FROM mcp_tokens
        JOIN mcp_grants ON mcp_grants.id = mcp_tokens.grant_id
        JOIN mcp_clients ON mcp_clients.id = mcp_grants.client_id
        WHERE mcp_tokens.token_hash = ? AND mcp_tokens.kind = 'access' AND mcp_tokens.expires_at >= ?
        """,
        (_hash(access_token), _now()),
    ).fetchone()
    return {**dict(row), "can_change": can_change(row["scope"])} if row is not None else None


def connections(database, user_id) -> list[dict]:
    """What a person has connected, newest first: [{id, name, host,
    connected_at, can_change}]."""
    rows = database.execute(
        """
        SELECT mcp_grants.id, mcp_grants.created_at, mcp_grants.scope, mcp_clients.name,
               mcp_clients.redirect_uris
        FROM mcp_grants JOIN mcp_clients ON mcp_clients.id = mcp_grants.client_id
        WHERE mcp_grants.user_id = ?
          AND mcp_grants.id IN (SELECT grant_id FROM mcp_tokens WHERE kind = 'refresh' AND expires_at >= ?)
        ORDER BY mcp_grants.created_at DESC
        """,
        (user_id, _now()),
    ).fetchall()
    found = []
    for row in rows:
        try:
            host = urlsplit(json.loads(row["redirect_uris"])[0]).hostname
        except (ValueError, IndexError, TypeError):
            host = None
        found.append({"id": row["id"], "name": row["name"], "host": host, "can_change": can_change(row["scope"]),
                      "connected_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(row["created_at"]))})
    return found


# -- pages and endpoints -------------------------------------------------------
def _json(body, status=200, **headers):
    answer = jsonify(body)
    answer.status_code = status
    answer.headers["Cache-Control"] = "no-store"
    for key, value in headers.items():
        answer.headers[key.replace("_", "-")] = value
    return answer


def _oauth_error(error: OAuthError):
    headers = {"WWW_Authenticate": 'Bearer error="invalid_client"'} if error.status == 401 else {}
    return _json({"error": error.code, "error_description": error.description}, error.status, **headers)


def _too_many():
    return _json({"error": "too_many_requests"}, 429, Retry_After="60")


def _back(redirect_uri, **params):
    answer = redirect(_with_params(redirect_uri, params), code=302)
    answer.headers["Referrer-Policy"] = "no-referrer"
    return answer


@bp.before_request
def _only_when_on():
    if not enabled():
        abort(404)


@bp.get("/.well-known/oauth-protected-resource")
@bp.get("/.well-known/oauth-protected-resource/mcp")
def resource_metadata():
    base = base_url()
    return _json({
        "resource": f"{base}/mcp",
        "authorization_servers": [base],
        "scopes_supported": ["read", "write"],
        "bearer_methods_supported": ["header"],
        "resource_name": "WebManager",
    }, Access_Control_Allow_Origin="*")


@bp.get("/.well-known/oauth-authorization-server")
@bp.get("/.well-known/oauth-authorization-server/mcp")
def server_metadata():
    base = base_url()
    return _json({
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": list(SCOPES),
        "authorization_response_iss_parameter_supported": True,
    }, Access_Control_Allow_Origin="*")


@bp.post("/oauth/register")
def register():
    if limiter("register", 20).over(request.remote_addr or ""):
        return _too_many()
    if not request.is_json:
        return _json({"error": "invalid_client_metadata",
                      "error_description": "Content-Type must be application/json"}, 400)
    try:
        registered = register_client(get_db(), request.get_json(silent=True))
    except OAuthError as error:
        return _oauth_error(error)
    current_app.logger.info("Claude connector: registered client %r (%s…)", registered["client_name"],
                            registered["client_id"][:12])
    return _json(registered, 201)


@bp.post("/oauth/token")
def token():
    if limiter("token", 60).over(request.remote_addr or ""):
        return _too_many()
    params = request.get_json(silent=True) if request.is_json else request.form.to_dict()
    if not isinstance(params, dict):
        return _json({"error": "invalid_request", "error_description": "Malformed body"}, 400)
    params = {key: str(value) for key, value in params.items() if value is not None}
    try:
        return _json(exchange(get_db(), params), Pragma="no-cache")
    except OAuthError as error:
        get_db().rollback()
        return _oauth_error(error)


def _invalid_page(message, status=400):
    return render_template("error.html", title="Can't connect Claude", message=message, error_code=status), status


@bp.route("/oauth/authorize", methods=("GET", "POST"))
def authorize():
    """The page where the signed-in person lets Claude in (GET), and their
    answer (POST: the same request again as hidden fields, checked again)."""
    database = get_db()
    posted = request.method == "POST"
    params = request.form if posted else request.args
    try:
        checked = check_authorize(database, params)
    except OAuthError as error:
        if error.redirect_uri:
            return _back(error.redirect_uri, error=error.code, error_description=error.description,
                         state=error.state)
        return _invalid_page(error.description)
    if g.user is None:
        if posted:
            return _invalid_page("You were signed out. Start connecting again from Claude.")
        return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))
    if not posted:
        answer = current_app.make_response(render_template(
            "mcp_authorize.html",
            title="Connect Claude",
            checked=checked,
            fields={key: params.get(key, "") for key in (
                "client_id", "redirect_uri", "response_type", "code_challenge", "code_challenge_method",
                "state", "scope", "resource")},
            redirect_host=urlsplit(checked["redirect_uri"]).netloc,
        ))
        # form-action also covers where the answer to the form redirects to,
        # so the client's own address has to be allowed for this one page.
        answer.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'self'; "
            f"frame-ancestors 'none'; form-action 'self' {redirect_origin(checked['redirect_uri'])}"
        )
        answer.headers["Referrer-Policy"] = "no-referrer"
        return answer
    validate_csrf()
    if request.form.get("decision") != "approve":
        return _back(checked["redirect_uri"], error="access_denied", state=checked["state"])
    changes = request.form.get("changes") == "on"
    checked["scope"] = _chosen_scope(checked["scope"], changes)
    code = issue_code(database, checked, g.user["id"])
    activity.record(database, "Connected Claude",
                    f"{checked['client_name']} ({'can make changes' if changes else 'read-only'})", user=g.user,
                    path=request.path)
    return _back(checked["redirect_uri"], code=code, state=checked["state"], iss=base_url())


@bp.post("/account/connections/<grant_id>/disconnect")
@login_required
def disconnect(grant_id):
    validate_csrf()
    database = get_db()
    row = database.execute(
        """
        SELECT mcp_grants.id, mcp_clients.name FROM mcp_grants
        JOIN mcp_clients ON mcp_clients.id = mcp_grants.client_id
        WHERE mcp_grants.id = ? AND mcp_grants.user_id = ?
        """,
        (grant_id, g.user["id"]),
    ).fetchone()
    if row is None:
        abort(404)
    database.execute("DELETE FROM mcp_grants WHERE id = ?", (row["id"],))
    database.commit()
    activity.record(database, "Disconnected Claude", row["name"], user=g.user, path=request.path)
    flash(f"Disconnected {row['name']}.", "success")
    return redirect(url_for("deployments.account") + "#claude")
