"""Connecting a person's GitHub account, so they can deploy any repository
they can read on GitHub, private ones included, without a deploy key.

A super admin registers a GitHub OAuth App once (System → Settings →
GitHub) and saves its client ID and secret here; they live in the database
(the secret encrypted), so replicas get them with everything else. Then
anyone can press "Connect GitHub" on Your account or Sources: GitHub asks
them to allow WebManager to read their repositories, and the access token it
gives back is stored encrypted on their account.

The token is only ever sent to github.com: to list their repositories, and
to Git as an HTTP header for https://github.com/ addresses of sources they
own (never on a command line, never in a stored remote URL). It's used for
every source of theirs on github.com, so scheduled updates keep working.
Disconnecting deletes it and asks GitHub to revoke it.
"""

import base64
import re
import hashlib
import secrets
import time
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
    for column in ("github_token", "github_login", "github_user_id", "github_connected_at"):
        if column not in columns:
            database.execute(f"ALTER TABLE users ADD COLUMN {column} TEXT")


def client(database) -> tuple[str, str] | None:
    """(client_id, client_secret) of the OAuth App, or None when not set up."""
    client_id = (get_setting(database, CLIENT_ID_SETTING) or "").strip()
    secret = decrypt(get_setting(database, CLIENT_SECRET_SETTING))
    return (client_id, secret) if client_id and secret else None


def connection(database, user_id) -> dict | None:
    """{"login", "connected_at"} of someone's GitHub connection, or None."""
    row = database.execute(
        "SELECT github_token, github_login, github_connected_at FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    if row is None or not row["github_token"]:
        return None
    return {"login": row["github_login"], "connected_at": row["github_connected_at"]}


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
    """Git environment for someone reaching a URL: their GitHub token when
    it's an https://github.com/ address and they've connected GitHub."""
    return git_auth_env(token_for(database, user_id)) if is_github_url(url) else {}


def failure_hint(database, user_id, url: str) -> str:
    """What to add to a failed clone/test message of a github.com address."""
    if not is_github_url(url) or client(database) is None:
        return ""
    linked = connection(database, user_id)
    if linked is None:
        return " If it's a private repository of yours, connect your GitHub account (Your account → GitHub) and try again."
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
        for repo in batch:
            if not isinstance(repo, dict) or not isinstance(repo.get("clone_url"), str):
                continue
            found.append({
                "full_name": str(repo.get("full_name") or ""),
                "url": repo["clone_url"],
                "private": bool(repo.get("private")),
                "branch": str(repo.get("default_branch") or ""),
                "description": str(repo.get("description") or "")[:200],
                "pushed_at": str(repo.get("pushed_at") or ""),
            })
        if len(batch) < 100:
            break
    return found


_repo_cache: dict[int, tuple[float, list]] = {}


def cached_repositories(user_id: int, token: str, refresh: bool = False) -> list[dict]:
    hit = _repo_cache.get(user_id)
    if hit and not refresh and time.monotonic() - hit[0] < 60:
        return hit[1]
    repos = list_repositories(token)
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
    app_client = client(database)
    if app_client is None:
        flash("GitHub isn't set up on this server yet." + (
            " Add it under System → Settings → GitHub." if g.user["is_admin"] else " Ask an administrator."),
            "error")
        return redirect(url_for("deployments.account") + "#github")
    callback = callback_url()
    # The OAuth App has one callback address: start there, so the browser
    # comes back to the same address (and session) it left from.
    if urlsplit(callback).netloc != request.host:
        return redirect(f"{callback.rsplit('/github/', 1)[0]}{url_for('github.connect')}"
                        + (f"?next={request.args['next']}" if request.args.get("next") in ("repos",) else ""))
    nonce = secrets.token_urlsafe(16)
    session["github_nonce"] = nonce
    session["github_next"] = "repos" if request.args.get("next") == "repos" else "account"
    state = _serializer().dumps({"u": g.user["id"], "n": nonce})
    return redirect(f"{AUTHORIZE_URL}?" + urlencode({
        "client_id": app_client[0], "redirect_uri": callback, "scope": SCOPE,
        "state": state, "allow_signup": "false",
    }))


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
    app_client = client(database)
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
        UPDATE users SET github_token = ?, github_login = ?, github_user_id = ?,
                         github_connected_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (encrypt(token), login, str(user.get("id") or "") if isinstance(user, dict) else "", g.user["id"]),
    )
    database.commit()
    from . import activity

    activity.record(database, "Connected GitHub", f"@{login}", user=g.user, path=request.path)
    _repo_cache.pop(g.user["id"], None)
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
    database.execute(
        "UPDATE users SET github_token = NULL, github_login = NULL, github_user_id = NULL, "
        "github_connected_at = NULL WHERE id = ?", (g.user["id"],),
    )
    database.commit()
    _repo_cache.pop(g.user["id"], None)
    app_client = client(database)
    if token and app_client:
        # Ask GitHub to forget it too; it's gone from here either way.
        try:
            requests.delete(f"{API}/applications/{app_client[0]}/grant", timeout=TIMEOUT,
                            auth=(app_client[0], app_client[1]), json={"access_token": token},
                            headers={"Accept": "application/vnd.github+json", "User-Agent": "WebManager"})
        except requests.RequestException:
            pass
    flash("Disconnected GitHub. Sources from private GitHub repositories stop updating until you connect "
          "again (or add the server's deploy key to them).", "success")
    return redirect(url_for("deployments.account") + "#github")


@bp.get("/github/repositories")
@login_required
def repositories():
    """Pick one of your GitHub repositories to add as a source."""
    database = get_db()
    if client(database) is None:
        abort(404)
    token = token_for(database, g.user["id"])
    if not token:
        return redirect(url_for("github.connect", next="repos"))
    error, repos = None, []
    try:
        repos = cached_repositories(g.user["id"], token, refresh=request.args.get("refresh") == "1")
    except GitHubError as exc:
        error = str(exc)
    query = (request.args.get("q") or "").strip().lower()[:100]
    if query:
        repos = [repo for repo in repos if query in repo["full_name"].lower() or query in repo["description"].lower()]
    added = {
        row["url"].lower().removesuffix(".git")
        for row in database.execute("SELECT url FROM repositories WHERE user_id = ?", (g.user["id"],)).fetchall()
    }
    from . import quotas

    return render_template(
        "github_repositories.html",
        title="Your GitHub repositories",
        repos=repos,
        added=added,
        query=query,
        error=error,
        github=connection(database, g.user["id"]),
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
