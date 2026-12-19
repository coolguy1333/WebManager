"""Connecting a person's GitHub account, so they can deploy any repository
they can read on GitHub, private ones included, without a deploy key.

Two ways, both set up once by a super admin under System → Settings →
GitHub and stored in the database (secrets encrypted), so replicas get them:

- **GitHub App (read-only).** The App has only Contents: read and Metadata:
  read. People connect with the App's user authorization and install the App
  on the accounts or organisations whose repositories they want. Their
  repositories are listed from their installations, and Git gets a short-lived
  installation token limited to the one repository and to reading it.
- **OAuth App (before 2.5).** Its "repo" scope gives full read and write access
  to all of a person's repositories. Existing connections keep working until
  the person reconnects; they're asked to, for read-only access.

Sign-in with GitHub (accounts.py) keeps using the OAuth client ID and secret
and never needs the App to be installed. Both share the one callback,
/github/callback; the signed state says which flow started.

Tokens are only ever sent to github.com: to list repositories, and to Git as
an HTTP header for https://github.com/ addresses of sources the person owns
(never on a command line, never in a stored remote URL). Installation tokens
live only in memory. Disconnecting deletes the connection and asks GitHub to
revoke it.
"""

import base64
import hashlib
import json
import re
import secrets
import threading
import time
from datetime import datetime
from urllib.parse import urlencode, urlsplit

import requests
from cryptography.fernet import Fernet, InvalidToken
from flask import (
    Blueprint, abort, current_app, flash, g, redirect, render_template, request, session, url_for,
)
from itsdangerous import BadSignature, URLSafeTimedSerializer

from .db import get_db, get_setting, set_setting
from .security import login_required, validate_csrf

bp = Blueprint("github", __name__)

AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
TOKEN_URL = "https://github.com/login/oauth/access_token"
API = "https://api.github.com"
SCOPE = "repo"  # read private repositories (GitHub has no read-only scope for code)
TIMEOUT = 15
STATE_MAX_AGE = 600
MAX_PAGES = 5  # 500 repositories, most recently pushed first
CLIENT_ID_SETTING = "github_client_id"
CLIENT_SECRET_SETTING = "github_client_secret"
CALLBACK_SETTING = "github_callback_url"
CALLBACK_RE = re.compile(r"^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?/github/callback$")
HOSTS = {"github.com", "www.github.com"}
# The GitHub App (read-only connections).
APP_ID_SETTING = "github_app_id"
APP_CLIENT_ID_SETTING = "github_app_client_id"
APP_CLIENT_SECRET_SETTING = "github_app_client_secret"
APP_PRIVATE_KEY_SETTING = "github_app_private_key"
APP_URL_SETTING = "github_app_url"
APP_URL_RE = re.compile(r"^https://github\.com/apps/[A-Za-z0-9-]{1,100}/?$")
APP_PERMISSIONS = {"contents": "read", "metadata": "read"}
TOKEN_MARGIN = 300  # renew an installation token this many seconds before it expires


class GitHubError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
def _fernet() -> Fernet:
    digest = hashlib.sha256(b"webmanager-github:" + str(current_app.config["SECRET_KEY"]).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt(token: str | None) -> str | None:
    if not token:
        return None
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return None


def ensure_columns(database):
    columns = {row["name"] for row in database.execute("PRAGMA table_info(users)").fetchall()}
    for column in ("github_token", "github_login", "github_user_id", "github_connected_at",
                   # 'app' for a GitHub App connection; NULL for one made through
                   # the OAuth App before 2.5.
                   "github_kind", "github_refresh_token", "github_token_expires_at"):
        if column not in columns:
            database.execute(f"ALTER TABLE users ADD COLUMN {column} TEXT")
    # Which repositories each person can reach through which installation of
    # the GitHub App (from GitHub, with their own token).
    database.execute(
        """
        CREATE TABLE IF NOT EXISTS github_app_repositories (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            installation_id INTEGER NOT NULL,
            full_name TEXT NOT NULL COLLATE NOCASE,
            private INTEGER NOT NULL DEFAULT 0,
            default_branch TEXT,
            description TEXT,
            pushed_at TEXT,
            refreshed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, full_name)
        )
        """
    )


def client(database) -> tuple[str, str] | None:
    """(client_id, client_secret) of the OAuth App, or None when not set up."""
    client_id = (get_setting(database, CLIENT_ID_SETTING) or "").strip()
    secret = decrypt(get_setting(database, CLIENT_SECRET_SETTING))
    return (client_id, secret) if client_id and secret else None


def is_app_client_id(client_id: str) -> bool:
    """GitHub App client IDs start with "Iv", OAuth App ones with "Ov"."""
    return (client_id or "").startswith("Iv")


def app(database) -> dict | None:
    """The GitHub App for read-only connections: {"app_id", "client_id",
    "client_secret", "private_key", "url"}, or None when it isn't set up. Its
    client ID and secret fall back to the sign-in ones when those are the
    same GitHub App's."""
    app_id = (get_setting(database, APP_ID_SETTING) or "").strip()
    key = decrypt(get_setting(database, APP_PRIVATE_KEY_SETTING))
    url = (get_setting(database, APP_URL_SETTING) or "").strip().rstrip("/")
    client_id = (get_setting(database, APP_CLIENT_ID_SETTING) or "").strip()
    secret = decrypt(get_setting(database, APP_CLIENT_SECRET_SETTING))
    if not client_id:
        signin = client(database)
        if signin is not None and is_app_client_id(signin[0]):
            client_id, secret = signin
    if not (app_id and key and url and client_id and secret):
        return None
    return {"app_id": app_id, "client_id": client_id, "client_secret": secret, "private_key": key, "url": url}


def install_url(database) -> str | None:
    configured = app(database)
    return f"{configured['url']}/installations/new" if configured else None


def connect_ready(database) -> bool:
    """Can people press Connect GitHub (the App, or the older OAuth App)?"""
    return app(database) is not None or client(database) is not None


def connection(database, user_id) -> dict | None:
    """{"login", "connected_at", "kind", "reconnect"} of someone's GitHub
    connection, or None. "reconnect": an OAuth connection (full access) while
    the read-only GitHub App is set up."""
    row = database.execute(
        "SELECT github_token, github_login, github_connected_at, github_kind FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    if row is None or not row["github_token"]:
        return None
    kind = "app" if row["github_kind"] == "app" else "oauth"
    return {"login": row["github_login"], "connected_at": row["github_connected_at"], "kind": kind,
            "reconnect": kind == "oauth" and app(database) is not None}


def token_for(database, user_id) -> str | None:
    row = database.execute("SELECT github_token FROM users WHERE id = ?", (user_id,)).fetchone()
    return decrypt(row["github_token"]) if row is not None else None


def is_github_url(url: str) -> bool:
    """An https:// address on github.com (where a token can be used)."""
    parts = urlsplit(url or "")
    return parts.scheme == "https" and (parts.hostname or "").lower() in HOSTS


def token_for_repository(database, repository) -> str | None:
    """The owner's GitHub token for a source on github.com, else None."""
    if not is_github_url(repository["url"]):
        return None
    return token_for(database, repository["user_id"])


def git_auth_env(token: str | None) -> dict:
    """Environment that makes Git send the token to https://github.com/
    only (an HTTP header scoped to that address), never on a command line."""
    if not token:
        return {}
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
    }


def git_env_for(database, user_id, url: str) -> dict:
    """Git environment for someone reaching a URL: for an https://github.com/
    address, a short-lived installation token for that one repository (GitHub
    App connections, and only for repositories their own installations reach),
    or their OAuth token (connections made before 2.5)."""
    if not is_github_url(url):
        return {}
    row = database.execute("SELECT github_kind FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is not None and row["github_kind"] == "app":
        return git_auth_env(_app_token_for(database, user_id, url))
    return git_auth_env(user_token(database, user_id))


def repository_path(url: str) -> str | None:
    """"owner/name" of an https://github.com/owner/name(.git) address."""
    if not is_github_url(url):
        return None
    path = urlsplit(url).path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if len(parts) != 2 or not all(re.fullmatch(r"[A-Za-z0-9._-]{1,100}", part) for part in parts):
        return None
    return path


# ---------------------------------------------------------------------------
# Tokens: refreshing user tokens, and installation tokens for Git
# ---------------------------------------------------------------------------
def _on_replica() -> bool:
    manager = current_app.extensions.get("replication_manager")
    return bool(manager is not None and manager.is_replica)


def user_token(database, user_id) -> str | None:
    """Someone's GitHub user token, renewed with its refresh token when it
    has expired (GitHub App user tokens last 8 hours). A replica never writes
    its own database or uses up a refresh token, so there an expired token
    is just None."""
    row = database.execute(
        "SELECT github_token, github_kind, github_refresh_token, github_token_expires_at FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()
    if row is None or not row["github_token"]:
        return None
    try:
        expires = float(row["github_token_expires_at"] or 0)
    except ValueError:
        expires = 0
    if not expires or time.time() < expires - 60:
        return decrypt(row["github_token"])
    refresh = decrypt(row["github_refresh_token"])
    oauth = app(database) if row["github_kind"] == "app" else None
    credentials = (oauth["client_id"], oauth["client_secret"]) if oauth else client(database)
    if not refresh or credentials is None or _on_replica():
        return None
    try:
        answer = requests.post(TOKEN_URL, timeout=TIMEOUT, headers={"Accept": "application/json"}, data={
            "client_id": credentials[0], "client_secret": credentials[1],
            "grant_type": "refresh_token", "refresh_token": refresh,
        })
        data = answer.json() if answer.ok else {}
    except (requests.RequestException, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("access_token"), str):
        return None
    _store_tokens(database, user_id, data)
    database.commit()
    return data["access_token"]


def _store_tokens(database, user_id, data: dict):
    """Save a user token answer from GitHub (with its refresh token and
    expiry, when GitHub gives them)."""
    expires_in = data.get("expires_in")
    expires_at = str(int(time.time() + int(expires_in))) if isinstance(expires_in, (int, str)) and str(
        expires_in).isdigit() else None
    refresh = data.get("refresh_token")
    database.execute(
        "UPDATE users SET github_token = ?, github_refresh_token = ?, github_token_expires_at = ? WHERE id = ?",
        (encrypt(data["access_token"]), encrypt(refresh) if isinstance(refresh, str) and refresh else None,
         expires_at, user_id),
    )


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def app_jwt(configured: dict) -> str:
    """A JSON Web Token (RS256, 9 minutes) that proves WebManager is the App."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    key = serialization.load_pem_private_key(configured["private_key"].encode(), password=None)
    now = int(time.time())
    signing_input = ".".join((
        _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode()),
        _b64url(json.dumps({"iat": now - 60, "exp": now + 540, "iss": str(configured["app_id"])},
                           separators=(",", ":")).encode()),
    ))
    signature = key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_b64url(signature)}"


_installation_tokens: dict[tuple[int, str], tuple[str, float]] = {}
_installation_lock = threading.Lock()


def installation_token(database, installation_id: int, repository: str) -> str | None:
    """A short-lived token that can only read one repository ("owner/name")
    of one installation. Kept in memory and renewed shortly before it expires;
    never stored."""
    configured = app(database)
    if configured is None:
        return None
    name = repository.split("/", 1)[1]
    key = (int(installation_id), repository.lower())
    with _installation_lock:
        cached = _installation_tokens.get(key)
        if cached and time.time() < cached[1] - TOKEN_MARGIN:
            return cached[0]
    try:
        answer = requests.post(
            f"{API}/app/installations/{int(installation_id)}/access_tokens", timeout=TIMEOUT,
            headers={"Authorization": f"Bearer {app_jwt(configured)}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "WebManager"},
            json={"repositories": [name], "permissions": APP_PERMISSIONS},
        )
        data = answer.json() if answer.status_code == 201 else {}
    except (requests.RequestException, ValueError) as exc:
        current_app.logger.warning("GitHub installation token not issued: %s", exc.__class__.__name__)
        return None
    except Exception:  # noqa: BLE001 - a bad private key must not break a pull
        current_app.logger.warning("GitHub installation token not issued: the App's private key didn't work")
        return None
    token = data.get("token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        current_app.logger.warning("GitHub didn't issue an installation token (answer %s)", answer.status_code)
        return None
    try:
        expires = datetime.fromisoformat(str(data.get("expires_at")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        expires = time.time() + 3000
    with _installation_lock:
        _installation_tokens[key] = (token, expires)
    return token


def _installation_for(database, user_id, repository: str) -> int | None:
    # GitHub matches owner and repository names in any case, so do we.
    row = database.execute(
        "SELECT installation_id FROM github_app_repositories WHERE user_id = ? AND full_name = ? COLLATE NOCASE",
        (user_id, repository),
    ).fetchone()
    return row["installation_id"] if row is not None else None


def _installation_from_github(database, user_id, repository: str) -> int | None:
    """Ask GitHub again which of this person's installations (their own
    account's or an organisation's) reaches a repository, saving the answer."""
    token = user_token(database, user_id)
    if not token:
        return None
    try:
        for repo in app_repositories(database, user_id, token):
            if repo["full_name"].lower() == repository.lower():
                return repo["installation_id"]
    except GitHubError:
        return None
    return None


def refresh_app_repositories(database, user_id) -> bool:
    """Ask GitHub again which repositories this person's installations of the
    App reach (their own account's and every organisation's they can see), so
    a repository that was moved or newly given to the App is found. True if
    GitHub answered. Nothing to do for OAuth connections or without one."""
    _repo_cache.pop(user_id, None)
    row = database.execute("SELECT github_kind FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None or row["github_kind"] != "app" or app(database) is None:
        return False
    token = user_token(database, user_id)
    if not token:
        return False
    try:
        app_repositories(database, user_id, token)
    except GitHubError as exc:
        current_app.logger.warning("Could not list the GitHub app's repositories: %s", exc)
        return False
    return True


def forget_repository(url: str):
    """Drop the installation tokens kept in memory for one repository (for
    example its old address after it moved), so none is reused for it."""
    repository = repository_path(url)
    if repository is None:
        return
    with _installation_lock:
        for key in [key for key in _installation_tokens if key[1] == repository.lower()]:
            _installation_tokens.pop(key, None)


def _app_token_for(database, user_id, url: str) -> str | None:
    """An installation token for a repository this person reaches through
    their own installations of the App (as GitHub told us with their own
    token), or None."""
    repository = repository_path(url)
    if repository is None or app(database) is None:
        return None
    installation = _installation_for(database, user_id, repository)
    if installation is not None:
        token = installation_token(database, installation, repository)
        if token:
            return token
    # Not known yet, or that installation no longer reaches it (the repository
    # moved to another account or organisation, or the App was installed
    # again): perhaps installed or given access since we last asked GitHub.
    found = _installation_from_github(database, user_id, repository)
    if found is None or found == installation:
        return None
    return installation_token(database, found, repository)


def failure_hint(database, user_id, url: str) -> str:
    """What to add to a failed clone/test message of a github.com address."""
    if not is_github_url(url) or not connect_ready(database):
        return ""
    linked = connection(database, user_id)
    if linked is None:
        return " If it's a private repository of yours, connect your GitHub account (Your account → GitHub) and try again."
    if linked["kind"] == "app":
        return (f" WebManager's GitHub app can't read it for @{linked['login']}: install the app on the account "
                f"or organisation that owns it and give it this repository ({install_url(database)}).")
    return (f" Your GitHub account @{linked['login']} can't read it either: check you have access, and if it "
            "belongs to an organisation, that the organisation allows this server's GitHub app.")


# ---------------------------------------------------------------------------
# GitHub API
# ---------------------------------------------------------------------------
def _api(method, path, token, **kwargs):
    try:
        response = requests.request(
            method, f"{API}{path}", timeout=TIMEOUT,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "WebManager"},
            **kwargs,
        )
    except requests.RequestException as exc:
        raise GitHubError(f"GitHub couldn't be reached: {exc.__class__.__name__}.") from exc
    if response.status_code == 401:
        raise GitHubError("GitHub no longer accepts this connection (it was revoked or expired). "
                          "Connect GitHub again.")
    if response.status_code >= 400:
        raise GitHubError(f"GitHub answered {response.status_code}.")
    return response


def list_repositories(token: str) -> list[dict]:
    """Repositories the person can read, most recently pushed first."""
    found = []
    for page in range(1, MAX_PAGES + 1):
        batch = _api("GET", "/user/repos", token, params={
            "per_page": 100, "page": page, "sort": "pushed",
            "affiliation": "owner,collaborator,organization_member",
        }).json()
        if not isinstance(batch, list):
            break
        found.extend(filter(None, (_repository_record(repo) for repo in batch)))
        if len(batch) < 100:
            break
    return found


def _repository_record(repo: dict, installation_id=None) -> dict | None:
    if not isinstance(repo, dict) or not isinstance(repo.get("clone_url"), str):
        return None
    return {
        "full_name": str(repo.get("full_name") or ""),
        "url": repo["clone_url"],
        "private": bool(repo.get("private")),
        "branch": str(repo.get("default_branch") or ""),
        "description": str(repo.get("description") or "")[:200],
        "pushed_at": str(repo.get("pushed_at") or ""),
        "installation_id": installation_id,
    }


def app_repositories(database, user_id, token: str) -> list[dict]:
    """The repositories this person reaches through their installations of
    the App, from GitHub with their own user token (so never another
    person's). Saved for Git to find the installation (not on a replica)."""
    found = []
    for page in range(1, MAX_PAGES + 1):
        data = _api("GET", "/user/installations", token, params={"per_page": 100, "page": page}).json()
        installations = data.get("installations") if isinstance(data, dict) else None
        if not isinstance(installations, list):
            break
        for installation in installations:
            if not isinstance(installation, dict) or not isinstance(installation.get("id"), int):
                continue
            for repo_page in range(1, MAX_PAGES + 1):
                listing = _api("GET", f"/user/installations/{installation['id']}/repositories", token,
                               params={"per_page": 100, "page": repo_page}).json()
                repos = listing.get("repositories") if isinstance(listing, dict) else None
                if not isinstance(repos, list):
                    break
                found.extend(filter(None, (_repository_record(repo, installation["id"]) for repo in repos)))
                if len(repos) < 100:
                    break
        if len(installations) < 100:
            break
    found.sort(key=lambda repo: repo["pushed_at"], reverse=True)
    if not _on_replica():
        database.execute("DELETE FROM github_app_repositories WHERE user_id = ?", (user_id,))
        database.executemany(
            """
            INSERT OR REPLACE INTO github_app_repositories
                (user_id, installation_id, full_name, private, default_branch, description, pushed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [(user_id, repo["installation_id"], repo["full_name"], int(repo["private"]), repo["branch"],
              repo["description"], repo["pushed_at"]) for repo in found if repo["full_name"]],
        )
        database.commit()
    return found


_repo_cache: dict[int, tuple[float, list]] = {}


def cached_repositories(user_id: int, token: str, refresh: bool = False, database=None,
                        kind: str = "oauth") -> list[dict]:
    hit = _repo_cache.get(user_id)
    if hit and not refresh and time.monotonic() - hit[0] < 60:
        return hit[1]
    repos = app_repositories(database, user_id, token) if kind == "app" else list_repositories(token)
    _repo_cache[user_id] = (time.monotonic(), repos)
    return repos


# ---------------------------------------------------------------------------
# The connect flow
# ---------------------------------------------------------------------------
def callback_url() -> str:
    """The address to register as the OAuth App's callback: the dashboard's
    primary address (GitHub allows only one)."""
    from .domains import dashboard_hostname

    pinned = (get_setting(get_db(), CALLBACK_SETTING) or "").strip()
    if pinned:
        return pinned  # exactly what the admin registered on GitHub
    host = dashboard_hostname() or request.host
    redirect_uri = current_app.config.get("GOOGLE_REDIRECT_URI") or ""
    scheme = urlsplit(redirect_uri).scheme or ("https" if request.is_secure
                                               or request.headers.get("X-Forwarded-Proto") == "https"
                                               else request.scheme)
    return f"{scheme}://{host}{url_for('github.callback')}"


def _serializer():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="webmanager-github-connect")


@bp.get("/github/connect")
@login_required
def connect():
    database = get_db()
    configured = app(database)
    app_client = (configured["client_id"], configured["client_secret"]) if configured else client(database)
    if app_client is None:
        flash("GitHub isn't set up on this server yet." + (
            " Add it under System → Settings → GitHub." if g.user["is_admin"] else " Ask an administrator."),
            "error")
        return redirect(url_for("deployments.account") + "#github")
    callback = callback_url()
    # GitHub knows one callback address: start there, so the browser comes
    # back to the same address (and session) it left from.
    if urlsplit(callback).netloc != request.host:
        return redirect(f"{callback.rsplit('/github/', 1)[0]}{url_for('github.connect')}"
                        + (f"?next={request.args['next']}" if request.args.get("next") in ("repos",) else ""))
    nonce = secrets.token_urlsafe(16)
    session["github_nonce"] = nonce
    session["github_next"] = "repos" if request.args.get("next") == "repos" else "account"
    kind = "app" if configured else "oauth"
    state = _serializer().dumps({"u": g.user["id"], "n": nonce, "k": kind})
    params = {"client_id": app_client[0], "redirect_uri": callback, "state": state, "allow_signup": "false"}
    if kind == "oauth":
        params["scope"] = SCOPE  # a GitHub App ignores scopes: its permissions decide
    return redirect(f"{AUTHORIZE_URL}?" + urlencode(params))


@bp.get("/github/callback")
def callback():
    """The one callback GitHub knows. Sign-in (accounts.py) and Connect
    GitHub share it; the signed state says which one started."""
    from . import accounts

    if accounts.is_signin_state(request.args.get("state", "")):
        return accounts.github_callback()
    if g.user is None:
        return redirect(url_for("auth.login"))
    database = get_db()
    account = url_for("deployments.account") + "#github"
    if not request.args.get("state") and request.args.get("setup_action") in ("install", "update"):
        # Back from installing the App on GitHub (no code is used without our
        # own signed state): look again at what it can reach.
        _repo_cache.pop(g.user["id"], None)
        flash("GitHub app installed. Your repositories are below.", "success")
        return redirect(url_for("github.repositories", refresh=1))
    try:
        state = _serializer().loads(request.args.get("state", ""), max_age=STATE_MAX_AGE)
    except BadSignature:
        flash("That GitHub sign-in expired or wasn't started here. Try Connect GitHub again.", "error")
        return redirect(account)
    nonce = session.pop("github_nonce", None)
    if not isinstance(state, dict) or state.get("u") != g.user["id"] or not nonce or state.get("n") != nonce:
        flash("That GitHub sign-in wasn't started from this account. Try Connect GitHub again.", "error")
        return redirect(account)
    if request.args.get("error"):
        flash("GitHub wasn't connected: access wasn't allowed.", "error")
        return redirect(account)
    kind = "app" if state.get("k") == "app" else "oauth"
    configured = app(database) if kind == "app" else None
    app_client = (configured["client_id"], configured["client_secret"]) if configured else (
        client(database) if kind == "oauth" else None)
    code = request.args.get("code", "")
    if app_client is None or not code or len(code) > 200:
        abort(400)
    try:
        response = requests.post(TOKEN_URL, timeout=TIMEOUT, headers={"Accept": "application/json"}, data={
            "client_id": app_client[0], "client_secret": app_client[1], "code": code,
            "redirect_uri": callback_url(),
        })
        data = response.json() if response.ok else {}
    except (requests.RequestException, ValueError):
        data = {}
    token = data.get("access_token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token or len(token) > 400:
        flash("GitHub didn't give WebManager access. Try again; if it keeps failing, ask an administrator "
              "to check the GitHub settings.", "error")
        return redirect(account)
    try:
        user = _api("GET", "/user", token).json()
    except (GitHubError, ValueError) as exc:
        flash(str(exc), "error")
        return redirect(account)
    login = str(user.get("login") or "")[:100] if isinstance(user, dict) else ""
    database.execute(
        """
        UPDATE users SET github_login = ?, github_user_id = ?, github_kind = ?,
                         github_connected_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (login, str(user.get("id") or "") if isinstance(user, dict) else "", "app" if kind == "app" else None,
         g.user["id"]),
    )
    _store_tokens(database, g.user["id"], {**data, "access_token": token})
    database.execute("DELETE FROM github_app_repositories WHERE user_id = ?", (g.user["id"],))
    database.commit()
    from . import activity

    activity.record(database, "Connected GitHub", f"@{login}", user=g.user, path=request.path)
    _repo_cache.pop(g.user["id"], None)
    if kind == "app":
        try:
            reachable = app_repositories(database, g.user["id"], token)
        except GitHubError:
            reachable = []
        if not reachable:
            flash(f"Connected GitHub as @{login}, read-only. Now install WebManager's GitHub app on the accounts "
                  f"or organisations whose repositories you want: {install_url(database)}", "success")
            session.pop("github_next", None)
            return redirect(account)
        flash(f"Connected GitHub as @{login}, read-only. You can deploy the repositories you gave the app.",
              "success")
    else:
        flash(f"Connected GitHub as @{login}. You can now deploy your GitHub repositories, private ones too.",
              "success")
    if session.pop("github_next", None) == "repos":
        return redirect(url_for("github.repositories"))
    return redirect(account)


@bp.post("/github/disconnect")
@login_required
def disconnect():
    validate_csrf()
    database = get_db()
    token = token_for(database, g.user["id"])
    linked = connection(database, g.user["id"])
    database.execute(
        "UPDATE users SET github_token = NULL, github_login = NULL, github_user_id = NULL, "
        "github_connected_at = NULL, github_kind = NULL, github_refresh_token = NULL, "
        "github_token_expires_at = NULL WHERE id = ?", (g.user["id"],),
    )
    database.execute("DELETE FROM github_app_repositories WHERE user_id = ?", (g.user["id"],))
    database.commit()
    _repo_cache.pop(g.user["id"], None)
    configured = app(database) if linked and linked["kind"] == "app" else None
    app_client = (configured["client_id"], configured["client_secret"]) if configured else client(database)
    if token and app_client:
        # Ask GitHub to forget it too; it's gone from here either way.
        try:
            requests.delete(f"{API}/applications/{app_client[0]}/grant", timeout=TIMEOUT,
                            auth=(app_client[0], app_client[1]), json={"access_token": token},
                            headers={"Accept": "application/vnd.github+json", "User-Agent": "WebManager"})
        except requests.RequestException:
            pass
    flash("Disconnected GitHub. Sources from private GitHub repositories stop updating until you connect "
          "again.", "success")
    return redirect(url_for("deployments.account") + "#github")


@bp.get("/github/repositories")
@login_required
def repositories():
    """Pick one of your GitHub repositories to add as a source."""
    database = get_db()
    if not connect_ready(database):
        abort(404)
    linked = connection(database, g.user["id"])
    if linked is None:
        return redirect(url_for("github.connect", next="repos"))
    token = user_token(database, g.user["id"])
    error, repos = None, []
    if not token:
        error = ("GitHub no longer accepts this connection (it expired). Connect GitHub again."
                 if not _on_replica() else
                 "Your GitHub sign-in needs renewing, which only the main server does. Open this page there.")
    else:
        try:
            repos = cached_repositories(g.user["id"], token, refresh=request.args.get("refresh") == "1",
                                        database=database, kind=linked["kind"])
        except GitHubError as exc:
            error = str(exc)
    query = (request.args.get("q") or "").strip().lower()[:100]
    if query:
        repos = [repo for repo in repos if query in repo["full_name"].lower() or query in repo["description"].lower()]
    from .git_service import repository_key

    # Compared as host/owner/name: a source added by its SSH address is the
    # same repository as the HTTPS address GitHub lists here.
    added = {
        repository_key(row["url"])
        for row in database.execute("SELECT url FROM repositories WHERE user_id = ?", (g.user["id"],)).fetchall()
    }
    repos = [{**repo, "is_added": repository_key(repo["url"]) in added} for repo in repos]
    from . import quotas

    return render_template(
        "github_repositories.html",
        title="Your GitHub repositories",
        repos=repos,
        added=added,
        query=query,
        error=error,
        github=linked,
        install_url=install_url(database) if linked["kind"] == "app" else None,
        source_limit_error=None if g.user["is_admin"] else quotas.check(database, g.user["id"], "sources"),
    )


def save_settings(database, client_id: str, client_secret: str | None, callback: str | None = None):
    """Store the OAuth App (super admins). A blank secret keeps the saved one.
    Raises ValueError."""
    import re

    client_id = (client_id or "").strip()
    if client_id and not re.fullmatch(r"[A-Za-z0-9._-]{8,100}", client_id):
        raise ValueError("That doesn't look like a GitHub client ID.")
    secret = (client_secret or "").strip()
    if secret and not re.fullmatch(r"[A-Za-z0-9._-]{20,200}", secret):
        raise ValueError("That doesn't look like a GitHub client secret.")
    if not client_id:
        set_setting(database, CLIENT_ID_SETTING, None)
        set_setting(database, CLIENT_SECRET_SETTING, None)
        return
    callback = (callback or "").strip()
    if callback and not CALLBACK_RE.fullmatch(callback):
        raise ValueError("The callback URL must look like https://your-dashboard/github/callback.")
    set_setting(database, CALLBACK_SETTING, callback or None)
    set_setting(database, CLIENT_ID_SETTING, client_id)
    if secret:
        set_setting(database, CLIENT_SECRET_SETTING, encrypt(secret))


def save_app_settings(database, form):
    """Store the GitHub App (super admins): App ID, client ID and secret,
    private key and its public link. A blank secret or key keeps the saved
    one; a blank App ID turns the App off. Raises ValueError."""
    app_id = (form.get("github_app_id") or "").strip()
    if not app_id:
        for key in (APP_ID_SETTING, APP_CLIENT_ID_SETTING, APP_CLIENT_SECRET_SETTING, APP_PRIVATE_KEY_SETTING,
                    APP_URL_SETTING):
            set_setting(database, key, None)
        return
    if not re.fullmatch(r"[0-9]{1,12}", app_id):
        raise ValueError("The App ID is a number, shown at the top of the GitHub app's settings page.")
    client_id = (form.get("github_app_client_id") or "").strip()
    if client_id and not re.fullmatch(r"Iv[A-Za-z0-9._-]{6,98}", client_id):
        raise ValueError("A GitHub app's client ID starts with Iv.")
    secret = (form.get("github_app_client_secret") or "").strip()
    if secret and not re.fullmatch(r"[A-Za-z0-9._-]{20,200}", secret):
        raise ValueError("That doesn't look like a GitHub client secret.")
    url = (form.get("github_app_url") or "").strip()
    if not APP_URL_RE.fullmatch(url):
        raise ValueError("The public link looks like https://github.com/apps/your-app.")
    key = (form.get("github_app_private_key") or "").strip().replace("\r\n", "\n")
    if key:
        if len(key) > 10000 or "PRIVATE KEY-----" not in key:
            raise ValueError("Paste the whole private key (.pem) file, from -----BEGIN to END-----.")
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import rsa

            loaded = serialization.load_pem_private_key(key.encode(), password=None)
            if not isinstance(loaded, rsa.RSAPrivateKey):
                raise ValueError
        except (ValueError, TypeError):
            raise ValueError("That private key couldn't be read. Paste the .pem file GitHub gave you.") from None
    elif not get_setting(database, APP_PRIVATE_KEY_SETTING):
        raise ValueError("Paste the app's private key too.")
    if client_id and not secret and not get_setting(database, APP_CLIENT_SECRET_SETTING):
        raise ValueError("Paste the app's client secret too.")
    if not client_id:
        signin = client(database)
        if signin is None or not is_app_client_id(signin[0]):
            raise ValueError("Paste the app's client ID and client secret.")
    set_setting(database, APP_ID_SETTING, app_id)
    set_setting(database, APP_URL_SETTING, url.rstrip("/"))
    set_setting(database, APP_CLIENT_ID_SETTING, client_id or None)
    if not client_id:
        set_setting(database, APP_CLIENT_SECRET_SETTING, None)
    elif secret:
        set_setting(database, APP_CLIENT_SECRET_SETTING, encrypt(secret))
    if key:
        set_setting(database, APP_PRIVATE_KEY_SETTING, encrypt(key))
    _installation_tokens.clear()
