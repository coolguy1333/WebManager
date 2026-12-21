import hmac
import secrets
from functools import wraps
from urllib.parse import urlsplit

from flask import abort, g, redirect, request, session, url_for


def insecure_cookie_reasons(config) -> list[str]:
    """What says this dashboard is used over https while session cookies
    aren't marked Secure (WEBMANAGER_SESSION_COOKIE_SECURE=0), so a browser
    would also send them over plain http. Empty when all is well."""
    if config.get("SESSION_COOKIE_SECURE"):
        return []
    reasons = []
    if urlsplit(config.get("GOOGLE_REDIRECT_URI") or "").scheme == "https":
        reasons.append("the Google sign-in address (WEBMANAGER_GOOGLE_REDIRECT_URI) starts with https")
    if config.get("SITE_PUBLIC_SCHEME") == "https":
        reasons.append("sites are served as https (WEBMANAGER_SITE_PUBLIC_SCHEME=https)")
    return reasons


# With secure cookies on, the sign-in cookie carries the "__Host-" prefix: a
# browser then only accepts it from this exact host over https, with no Domain.
# A website hosted on a neighbouring name (site.example.com next to
# dashboard.example.com) can't plant its own copy for the dashboard any more.
PLAIN_SESSION_COOKIE = "session"
HOST_SESSION_COOKIE = "__Host-session"
SESSION_COOKIE_NAMES = (PLAIN_SESSION_COOKIE, HOST_SESSION_COOKIE)


def session_cookie_name(secure) -> str:
    return HOST_SESSION_COOKIE if secure else PLAIN_SESSION_COOKIE


def csrf_token():
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


# Set only by the Claude connector for the dashboard action it runs inside this
# process (mcp.py). A web request can't set it: a WSGI server only fills in
# HTTP_* keys from what a client sends.
CONNECTOR_ENVIRON = "webmanager.connector"


def connector_request():
    """Who the Claude connector is acting for in this request ({"user_id",
    "client"}), or None for an ordinary request."""
    return request.environ.get(CONNECTOR_ENVIRON)


def validate_csrf():
    if connector_request() is not None:
        return  # it came with a Bearer token, which a browser never sends by itself
    expected = session.get("_csrf_token", "")
    supplied = request.form.get("_csrf_token", "")
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        abort(400, "Invalid CSRF token.")


def login_required(view):
    @wraps(view)
    def wrapped_view(**kwargs):
        if g.user is None:
            # Come back to the same page, query included (?section=updates):
            # only for a GET, which can simply be loaded again.
            target = request.full_path.rstrip("?") if request.method == "GET" else request.path
            return redirect(url_for("auth.login", next=target))
        return view(**kwargs)

    return wrapped_view



def safe_local_path(value):
    """Return value only if it is a same-origin absolute path, else None.

    Rejects scheme-relative (//host), backslash (/\\host, treated as // by
    browsers), and control-character tricks that enable open redirects.
    """
    if not value or not isinstance(value, str):
        return None
    if "\\" in value or any(ord(character) < 32 or ord(character) == 127 for character in value):
        return None
    if not value.startswith("/") or value.startswith("//"):
        return None
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc:
        return None
    return value
