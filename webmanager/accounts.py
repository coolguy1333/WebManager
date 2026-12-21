"""Signing up and signing in without Google: with an email and a password,
with a link sent by email, or with a GitHub account.

Both are off until a super admin turns them on (System → Settings → Sign-in),
so an existing install behaves as before. Who may create an account follows
the same rule as Google sign-in: only addresses on the allowed lists
(WEBMANAGER_GOOGLE_ALLOWED_EMAILS / _DOMAINS), unless "anyone may sign up"
is on.

- Email and password: the address must be confirmed through a link sent by
  email before the account can be used (so nobody can take an address, or an
  allowed domain, they don't own). That needs email set up (mailer.py).
  Passwords are hashed with scrypt (Werkzeug). Forgot-password links work
  once and expire after an hour.
- Email sign-in links: someone types their address and gets a link that
  signs them in (no password). It works once, for 15 minutes, and opening it
  only shows a button (a mail scanner following it changes nothing). An
  address allowed to sign up gets a new account the same way. Needs email.
- GitHub: uses the same GitHub OAuth App as Connect GitHub, asking only for
  the profile and email addresses (not repositories). Only GitHub-verified
  addresses count. An existing account with that address is linked.

Messages never say whether an address has an account. Attempts are rate
limited per address and per IP. Every write is a POST, so on a replica it is
forwarded to the primary like everything else.
"""

import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque
from urllib.parse import urlencode, urlsplit

import requests
from flask import (
    Blueprint, abort, current_app, flash, g, redirect, render_template, request, session, url_for,
)
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

from . import activity, github, mailer
from .db import get_db, get_setting, set_setting
from .security import login_required, safe_local_path, validate_csrf

bp = Blueprint("accounts", __name__, url_prefix="/auth")
callback_bp = Blueprint("accounts_github", __name__)

PASSWORD_MIN = 10
PASSWORD_MAX = 200
VERIFY_MAX_AGE = 2 * 24 * 3600
RESET_MAX_AGE = 3600
LINK_MAX_AGE = 15 * 60
GITHUB_SCOPE = "read:user user:email"
SETTINGS = {
    "signin_password": "Email and password",
    "signin_email_link": "Email sign-in links",
    "signin_github": "GitHub",
    "signup_open": "Anyone may sign up",
}
CHECK_INBOX = ("If that address can have an account here, an email is on its way with a link. "
               "It can take a minute; check your spam folder too.")


# ---------------------------------------------------------------------------
# Settings and rules
# ---------------------------------------------------------------------------
def ensure_columns(database):
    columns = {row["name"] for row in database.execute("PRAGMA table_info(users)").fetchall()}
    # notify_prefs: which messages go to the webhook and which by email (JSON).
    for column in ("email_verified_at", "github_login_id", "notify_webhook_url", "notify_prefs"):
        if column not in columns:
            database.execute(f"ALTER TABLE users ADD COLUMN {column} TEXT")
    # Raised to end every sign-in of an account at once (see session_epoch).
    if "session_epoch" not in columns:
        database.execute("ALTER TABLE users ADD COLUMN session_epoch INTEGER NOT NULL DEFAULT 0")
    database.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS users_github_login_uq ON users(github_login_id) "
        "WHERE github_login_id IS NOT NULL"
    )
    # Emailed links that sign someone in, once used: they never work again,
    # whatever else changes (see use_link).
    database.execute("CREATE TABLE IF NOT EXISTS used_links (digest TEXT PRIMARY KEY, expires_at REAL NOT NULL)")


def link_used(database, token: str) -> bool:
    import hashlib

    digest = hashlib.sha256(token.encode()).hexdigest()
    return database.execute("SELECT 1 FROM used_links WHERE digest = ?", (digest,)).fetchone() is not None


def use_link(database, token: str, max_age: int) -> bool:
    """Mark an emailed sign-in link used; False if it already was. Done
    before signing in, in the primary's database (a replica forwards these
    POSTs, and refuses them if it can't), so a link works exactly once even
    when nothing else about the account changes."""
    import hashlib

    digest = hashlib.sha256(token.encode()).hexdigest()
    database.execute("DELETE FROM used_links WHERE expires_at < ?", (time.time(),))
    import sqlite3

    try:
        database.execute("INSERT INTO used_links (digest, expires_at) VALUES (?, ?)",
                         (digest, time.time() + max_age + 60))
    except sqlite3.IntegrityError:
        return False  # used before
    database.commit()
    return True


def _flag(database, key) -> bool:
    return get_setting(database, key) == "1"


def policy(database) -> dict:
    password = _flag(database, "signin_password")
    github_on = _flag(database, "signin_github") and github.client(database) is not None
    return {
        "password_login": password,
        "password_signup": password and mailer.configured(database),
        "email_link": _flag(database, "signin_email_link") and mailer.configured(database),
        "github": github_on,
        "open": _flag(database, "signup_open"),
        "mail": mailer.configured(database),
        "github_app": github.client(database) is not None,
    }


def save_policy(database, form):
    for key in SETTINGS:
        set_setting(database, key, "1" if form.get(key) == "1" else None)


def signup_open(database) -> bool:
    return _flag(database, "signup_open")


def may_create(database, email: str) -> bool:
    """May someone with this (verified) address get a new account?"""
    if _flag(database, "signup_open"):
        return True
    from .auth import _configured_values

    email = email.lower()
    domain = email.rsplit("@", 1)[-1]
    return email in _configured_values("GOOGLE_ALLOWED_EMAILS") or domain in _configured_values("GOOGLE_ALLOWED_DOMAINS")


def has_password(user) -> bool:
    value = user["password_hash"] or ""
    return value.startswith(("scrypt:", "pbkdf2:"))


def session_epoch(database, user_id) -> int:
    """A number every sign-in of this account carries. A sign-in whose number
    is no longer the account's is over: that is how a password change, a
    reset or "Sign out everywhere" ends the sign-ins on other devices (the
    sign-in itself lives in a cookie, which can't be taken back).

    0 where the column isn't there yet: a replica reading a copy from a
    primary that hasn't been updated."""
    try:
        row = database.execute("SELECT session_epoch FROM users WHERE id = ?", (user_id,)).fetchone()
    except sqlite3.OperationalError:
        return 0
    return int(row["session_epoch"] or 0) if row is not None else 0


def end_other_sign_ins(database, user_id) -> None:
    """Every sign-in of this account stops working. Doesn't commit. The
    caller keeps its own browser signed in with keep_signed_in()."""
    try:
        database.execute("UPDATE users SET session_epoch = COALESCE(session_epoch, 0) + 1 WHERE id = ?", (user_id,))
    except sqlite3.OperationalError:  # no column yet (see session_epoch)
        pass


def keep_signed_in(database, user_id) -> None:
    session["epoch"] = session_epoch(database, user_id)


def forget_unproven_password(database, user) -> None:
    """Called when someone proves an address another way (an emailed sign-in
    link, GitHub, Google) on an account whose password sign-up was never
    confirmed. That password may be a stranger's, who signed up with this
    address hoping its owner would turn up later: it must stop working. The
    owner can set their own with "Forgot your password?". Doesn't commit."""
    if user is not None and not user["email_verified_at"] and has_password(user):
        database.execute("UPDATE users SET password_hash = 'email-link-only' WHERE id = ?", (user["id"],))
        end_other_sign_ins(database, user["id"])


def check_new_password(password: str, email: str = "") -> str | None:
    if len(password) < PASSWORD_MIN:
        return f"Use at least {PASSWORD_MIN} characters."
    if len(password) > PASSWORD_MAX:
        return f"Use at most {PASSWORD_MAX} characters."
    if email and password.lower() == email.lower():
        return "Don't use your email address as your password."
    if len(set(password)) < 4:
        return "That password is too easy to guess."
    return None


# ---------------------------------------------------------------------------
# Rate limits (per server process; enough to slow guessing)
# ---------------------------------------------------------------------------
_attempts: dict = defaultdict(deque)
_attempts_lock = threading.Lock()
LIMITS = {"login": (10, 900), "signup": (5, 3600), "mail": (5, 3600)}


def _limited(kind: str, *keys) -> bool:
    """Count one attempt; True if this one is over the limit."""
    count, window = LIMITS[kind]
    now = time.monotonic()
    over = False
    with _attempts_lock:
        for key in keys:
            bucket = _attempts[(kind, key)]
            while bucket and now - bucket[0] > window:
                bucket.popleft()
            if len(bucket) >= count:
                over = True
            bucket.append(now)
    return over


def _client_ip() -> str:
    return request.remote_addr or "unknown"


# ---------------------------------------------------------------------------
# Links in emails
# ---------------------------------------------------------------------------
def _serializer(salt):
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt=salt)


def public_url(path: str) -> str:
    """An absolute address on the dashboard's main address."""
    from .domains import dashboard_hostname

    host = dashboard_hostname() or request.host
    scheme = urlsplit(current_app.config.get("GOOGLE_REDIRECT_URI") or "").scheme or request.scheme
    return f"{scheme}://{host}{path}"


def _password_fingerprint(user) -> str:
    # Changes whenever the password does, so a reset link works once.
    return (user["password_hash"] or "")[-16:]


def send_verification(database, user):
    token = _serializer("webmanager-verify-email").dumps({"u": user["id"], "e": user["email"]})
    link = public_url(url_for("accounts.verify", token=token))
    mailer.send(database, user["email"], "Confirm your email for WebManager", (
        f"Hello,\n\nConfirm your email address to start using WebManager:\n\n{link}\n\n"
        "The link works for 2 days. If you didn't sign up, ignore this email.\n"))


def send_reset(database, user):
    token = _serializer("webmanager-reset-password").dumps({"u": user["id"], "f": _password_fingerprint(user)})
    link = public_url(url_for("accounts.reset", token=token))
    mailer.send(database, user["email"], "Reset your WebManager password", (
        f"Hello,\n\nSomeone (hopefully you) asked to reset the password for this address.\n\n{link}\n\n"
        "The link works once, for 1 hour. If you didn't ask, ignore this email: nothing changes.\n"))


def _login_fingerprint(user) -> str:
    # Changes whenever the person signs in, so a sign-in link works once.
    return str(user["last_login_at"] or "") if user is not None else ""


def send_signin_link(database, email, user):
    """A link that signs this address in (``user`` None: makes the account)."""
    token = _serializer("webmanager-signin-link").dumps(
        {"e": email, "u": user["id"] if user is not None else None, "f": _login_fingerprint(user)})
    link = public_url(url_for("accounts.email_link", token=token))
    what = "sign in to WebManager" if user is not None else "create your WebManager account and sign in"
    mailer.send(database, email, "Your WebManager sign-in link", (
        f"Hello,\n\nUse this link to {what}:\n\n{link}\n\n"
        "It works once, for 15 minutes. If you didn't ask for it, ignore this email: nobody can use it "
        "without access to your inbox.\n"))


def send_already_registered(database, email):
    link = public_url(url_for("auth.login"))
    mailer.send(database, email, "You already have a WebManager account", (
        f"Hello,\n\nSomeone tried to sign up with this address, but it already has an account.\n"
        f"Sign in here: {link}\n\nForgot your password? Use \"Forgot password\" on that page. "
        "If it wasn't you, ignore this email.\n"))


# ---------------------------------------------------------------------------
# Signing someone in
# ---------------------------------------------------------------------------
def landing(user_id, next_url=None) -> str:
    """Where someone goes right after signing in, whichever way: the page
    they asked for, else the getting-started guide the first time, else the
    dashboard."""
    wanted = safe_local_path(next_url)
    if wanted:
        return wanted
    row = get_db().execute("SELECT welcomed_at FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is not None and not row["welcomed_at"]:
        return url_for("deployments.welcome")
    return url_for("deployments.dashboard")


def _sign_in(user_id, next_url=None):
    from .auth import on_replica

    database = get_db()
    if not on_replica():  # a replica never writes its own database
        database.execute("UPDATE users SET last_login_at = CURRENT_TIMESTAMP WHERE id = ?", (user_id,))
        database.commit()
    session.clear()
    session["user_id"] = user_id
    keep_signed_in(database, user_id)
    session.permanent = True
    activity.record_sign_in(current_app, user_id)
    return redirect(landing(user_id, next_url))


def _new_username(database, email):
    from .auth import _unique_username

    return _unique_username(database, email)


def _create_user(database, email, display_name, provider, password_hash, verified, github_id=None):
    from .activity import is_reserved_name

    if not display_name or is_reserved_name(display_name):
        display_name = None
    return database.execute(
        """
        INSERT INTO users (username, password_hash, email, display_name, auth_provider, is_admin,
                           email_verified_at, github_login_id)
        VALUES (?, ?, ?, ?, ?, 0, CASE WHEN ? THEN CURRENT_TIMESTAMP END, ?)
        """,
        (_new_username(database, email), password_hash, email, display_name, provider, int(verified), github_id),
    ).lastrowid


# ---------------------------------------------------------------------------
# Email and password
# ---------------------------------------------------------------------------
@bp.before_app_request
def _no_signup_on_a_replica():
    """New accounts are never admins, so a replica (admins only) refuses the
    sign-up page and its POST here, before the POST could be forwarded to the
    primary."""
    if request.endpoint != "accounts.signup":
        return None
    from .auth import on_replica, replica_refusal

    if not on_replica():
        return None
    flash(replica_refusal(), "error")
    return redirect(url_for("auth.login"))


@bp.route("/signup", methods=("GET", "POST"))
def signup():
    if g.user is not None:
        return redirect(url_for("deployments.dashboard"))
    database = get_db()
    rules = policy(database)
    from .auth import google_is_configured

    if not rules["password_signup"] and not rules["github"] and not google_is_configured():
        flash("Signing up isn't open on this server. Ask an administrator for an account.", "error")
        return redirect(url_for("auth.login"))
    form = {"email": "", "display_name": ""}
    if request.method == "POST":
        validate_csrf()
        if not rules["password_signup"]:
            abort(404)
        email = (request.form.get("email") or "").strip().lower()
        display_name = " ".join((request.form.get("display_name") or "").split())[:100]
        password = request.form.get("password") or ""
        form = {"email": email, "display_name": display_name}
        problem = None
        if not mailer.EMAIL_RE.fullmatch(email):
            problem = "Enter your email address."
        elif password != (request.form.get("password_again") or ""):
            problem = "The two passwords don't match."
        else:
            problem = check_new_password(password, email)
        if problem is None and _limited("signup", _client_ip()):
            problem = "Too many sign-ups from here. Try again in an hour."
        if problem is None and not may_create(database, email):
            problem = "Sign-ups on this server are only for invited addresses. Ask an administrator."
        if problem:
            flash(problem, "error")
            return render_template("auth/signup.html", title="Create an account", rules=rules, form=form), 422
        existing = database.execute("SELECT * FROM users WHERE email = ? COLLATE NOCASE", (email,)).fetchone()
        try:
            if existing is None:
                user_id = _create_user(database, email, display_name, "password",
                                       generate_password_hash(password), verified=False)
                database.commit()
                user = database.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
                try:
                    send_verification(database, user)
                except mailer.MailError:
                    database.execute("DELETE FROM users WHERE id = ?", (user_id,))
                    database.commit()
                    raise
            elif not existing["email_verified_at"] and has_password(existing) and existing["is_active"]:
                # Signed up before but never confirmed: take the new password, send again.
                database.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                                 (generate_password_hash(password), existing["id"]))
                database.commit()
                send_verification(database, existing)
            else:
                send_already_registered(database, email)
        except mailer.MailError as exc:
            current_app.logger.warning("Sign-up email not sent: %s", exc)
            flash("The confirmation email couldn't be sent. Try again later, or ask an administrator.", "error")
            return render_template("auth/signup.html", title="Create an account", rules=rules, form=form), 503
        return render_template("auth/check_inbox.html", title="Check your email", message=CHECK_INBOX)
    return render_template("auth/signup.html", title="Create an account", rules=rules, form=form)


@bp.route("/verify", methods=("GET", "POST"))
def verify():
    """The link in the email. Confirming is a POST (a button), so a mail
    scanner opening the link changes nothing, and a replica forwards it."""
    token = request.values.get("token", "")
    try:
        data = _serializer("webmanager-verify-email").loads(token, max_age=VERIFY_MAX_AGE)
    except BadSignature:
        flash("That link has expired or isn't valid. Sign up again to get a new one.", "error")
        return redirect(url_for("auth.login"))
    database = get_db()
    user = database.execute("SELECT * FROM users WHERE id = ?", (data.get("u"),)).fetchone()
    if user is None or (user["email"] or "").lower() != str(data.get("e", "")).lower() or not user["is_active"]:
        flash("That link isn't valid any more.", "error")
        return redirect(url_for("auth.login"))
    if link_used(database, token):
        flash("That link was already used. Sign in instead.", "error")
        return redirect(url_for("auth.login"))
    if request.method == "POST":
        validate_csrf()
        from .auth import on_replica

        # It signs in, so it works once (see email_link for the replica).
        if on_replica() or not use_link(database, token, VERIFY_MAX_AGE):
            flash("That link was already used, or only works on the main server. Sign in instead.", "error")
            return redirect(url_for("auth.login"))
        if not user["email_verified_at"]:
            database.execute("UPDATE users SET email_verified_at = CURRENT_TIMESTAMP WHERE id = ?", (user["id"],))
            database.commit()
        flash("Your email is confirmed. Welcome to WebManager!", "success")
        return _sign_in(user["id"])
    return render_template("auth/confirm.html", title="Confirm your email", token=token, email=user["email"])


@bp.post("/password")
def password_login():
    validate_csrf()
    database = get_db()
    if not policy(database)["password_login"]:
        abort(404)
    email = (request.form.get("email") or "").strip().lower()
    password = request.form.get("password") or ""
    next_url = request.form.get("next")
    back = redirect(url_for("auth.login", next=safe_local_path(next_url)))
    # Shown again in the email box after a miss, so only the password is retyped.
    # Kept in the session, not the address: an address ends up in history and logs.
    session["login_email"] = email[:254]
    if _limited("login", _client_ip(), email):
        flash("Too many tries. Wait a few minutes and try again.", "error")
        return back
    user = database.execute("SELECT * FROM users WHERE email = ? COLLATE NOCASE", (email,)).fetchone()
    if user is None or not has_password(user) or not check_password_hash(user["password_hash"], password):
        flash("That email and password don't match an account.", "error")
        return back
    if not user["is_active"]:
        flash("This WebManager account has been disabled.", "error")
        return back
    if not user["email_verified_at"]:
        try:
            if not _limited("mail", email):
                send_verification(database, user)
        except mailer.MailError:
            pass
        flash("Confirm your email first: we've sent the link again.", "error")
        return back
    return _sign_in(user["id"], next_url)


@bp.post("/email-link/send")
def email_link_request():
    """Email me a sign-in link. The answer never says whether the address
    has an account."""
    validate_csrf()
    database = get_db()
    if not policy(database)["email_link"]:
        abort(404)
    email = (request.form.get("email") or "").strip().lower()
    if not mailer.EMAIL_RE.fullmatch(email):
        flash("Enter your email address.", "error")
        return redirect(url_for("auth.login"))
    if not _limited("mail", _client_ip(), email):
        user = database.execute("SELECT * FROM users WHERE email = ? COLLATE NOCASE", (email,)).fetchone()
        from .auth import on_replica

        try:
            if user is not None and user["is_active"]:
                send_signin_link(database, email, user)
            elif user is None and not on_replica() and may_create(database, email):
                send_signin_link(database, email, None)
        except mailer.MailError as exc:
            current_app.logger.warning("Sign-in link not sent: %s", exc)
    return render_template("auth/check_inbox.html", title="Check your email", message=(
        "If that address can sign in here, an email is on its way with a sign-in link. It works once, for 15 "
        "minutes. It can take a minute; check your spam folder too."))


@bp.route("/email-link", methods=("GET", "POST"))
def email_link():
    """The link in the email. Opening it shows a button; signing in is the
    POST, so a mail scanner following the link changes nothing (and a
    replica forwards it to the primary)."""
    token = request.values.get("token", "")
    database = get_db()
    invalid = redirect(url_for("auth.login"))
    if not policy(database)["email_link"]:
        flash("Email sign-in links are turned off here.", "error")
        return invalid
    try:
        data = _serializer("webmanager-signin-link").loads(token, max_age=LINK_MAX_AGE)
    except BadSignature:
        data = None
    email = str(data.get("e") or "").lower() if isinstance(data, dict) else ""
    if not email:
        flash("That sign-in link has expired or isn't valid. Ask for a new one.", "error")
        return invalid
    user = database.execute("SELECT * FROM users WHERE email = ? COLLATE NOCASE", (email,)).fetchone()
    if data.get("u") is not None:
        valid = (user is not None and user["id"] == data["u"] and user["is_active"]
                 and _login_fingerprint(user) == data.get("f"))
    else:
        valid = user is None and may_create(database, email)
    if not valid or link_used(database, token):
        flash("That sign-in link was already used or isn't valid any more. Ask for a new one.", "error")
        return invalid
    if request.method == "GET":
        return render_template("auth/email_link.html", title="Create your account" if user is None else "Sign in",
                               token=token, email=email, new=user is None)
    validate_csrf()
    from .auth import on_replica

    if on_replica():
        # This POST is normally forwarded to the primary, which records the
        # link as used. A replica can't record that itself, so it never signs
        # anyone in with a link (or it could be used again here).
        flash("Sign-in links work on the main server only. Ask for a new link there.", "error")
        return invalid
    if not use_link(database, token, LINK_MAX_AGE):
        flash("That sign-in link was already used or isn't valid any more. Ask for a new one.", "error")
        return invalid
    if user is None:
        user_id = _create_user(database, email, "", "email", "email-link-only", verified=True)
        database.commit()
        return _sign_in(user_id)
    if not user["email_verified_at"]:
        # Following the emailed link proves the address.
        forget_unproven_password(database, user)
        database.execute("UPDATE users SET email_verified_at = CURRENT_TIMESTAMP WHERE id = ?", (user["id"],))
        database.commit()
    return _sign_in(user["id"])


@bp.route("/forgot", methods=("GET", "POST"))
def forgot():
    database = get_db()
    if not policy(database)["password_login"] or not mailer.configured(database):
        abort(404)
    if request.method == "POST":
        validate_csrf()
        email = (request.form.get("email") or "").strip().lower()
        if not _limited("mail", _client_ip(), email):
            user = database.execute("SELECT * FROM users WHERE email = ? COLLATE NOCASE AND is_active = 1",
                                    (email,)).fetchone()
            if user is not None and has_password(user):
                try:
                    send_reset(database, user)
                except mailer.MailError as exc:
                    current_app.logger.warning("Reset email not sent: %s", exc)
        return render_template("auth/check_inbox.html", title="Check your email", message=(
            "If that address has a password here, an email is on its way with a link to choose a new one."))
    return render_template("auth/forgot.html", title="Forgot your password")


@bp.route("/reset", methods=("GET", "POST"))
def reset():
    token = request.values.get("token", "")
    database = get_db()
    try:
        data = _serializer("webmanager-reset-password").loads(token, max_age=RESET_MAX_AGE)
    except BadSignature:
        data = None
    user = database.execute("SELECT * FROM users WHERE id = ?", (data.get("u"),)).fetchone() if data else None
    if user is None or not user["is_active"] or _password_fingerprint(user) != data.get("f"):
        flash("That link has expired or was already used. Ask for a new one.", "error")
        return redirect(url_for("auth.login"))
    if link_used(database, token):
        flash("That link has expired or was already used. Ask for a new one.", "error")
        return redirect(url_for("auth.login"))
    if request.method == "POST":
        validate_csrf()
        password = request.form.get("password") or ""
        problem = (check_new_password(password, user["email"] or "")
                   or (None if password == request.form.get("password_again") else "The two passwords don't match."))
        if problem:
            flash(problem, "error")
            return render_template("auth/reset.html", title="Choose a new password", token=token), 422
        from .auth import on_replica

        if on_replica() or not use_link(database, token, RESET_MAX_AGE):
            flash("That link has expired or was already used, or only works on the main server. "
                  "Ask for a new one.", "error")
            return redirect(url_for("auth.login"))
        # Following the emailed link proves the address too.
        database.execute(
            "UPDATE users SET password_hash = ?, email_verified_at = COALESCE(email_verified_at, CURRENT_TIMESTAMP) "
            "WHERE id = ?", (generate_password_hash(password), user["id"]))
        end_other_sign_ins(database, user["id"])
        database.commit()
        flash("Your password is changed.", "success")
        return _sign_in(user["id"])
    return render_template("auth/reset.html", title="Choose a new password", token=token)


@bp.post("/password/change")
@login_required
def change_password():
    validate_csrf()
    database = get_db()
    user = database.execute("SELECT * FROM users WHERE id = ?", (g.user["id"],)).fetchone()
    back = redirect(url_for("deployments.account") + "#password")
    if not has_password(user) or not check_password_hash(user["password_hash"], request.form.get("current") or ""):
        flash("Your current password isn't right.", "error")
        return back
    password = request.form.get("password") or ""
    problem = (check_new_password(password, user["email"] or "")
               or (None if password == request.form.get("password_again") else "The two new passwords don't match."))
    if problem:
        flash(problem, "error")
        return back
    database.execute("UPDATE users SET password_hash = ? WHERE id = ?", (generate_password_hash(password), user["id"]))
    end_other_sign_ins(database, user["id"])
    database.commit()
    keep_signed_in(database, user["id"])
    flash("Your password is changed. Other devices signed in to your account were signed out.", "success")
    return back


@bp.post("/sign-out-everywhere")
@login_required
def sign_out_everywhere():
    """End every sign-in of this account, this browser's included."""
    validate_csrf()
    database = get_db()
    end_other_sign_ins(database, g.user["id"])
    database.commit()
    session.clear()
    flash("You're signed out everywhere. Sign in again to carry on.", "success")
    return redirect(url_for("auth.login"))


# ---------------------------------------------------------------------------
# GitHub
# ---------------------------------------------------------------------------
def github_callback_url() -> str:
    # Exactly the registered callback: GitHub Apps (and strict setups)
    # refuse anything else, even a sub-path.
    return github.callback_url()


def is_signin_state(state: str) -> bool:
    try:
        _serializer("webmanager-github-signin").loads(state, max_age=600)
    except BadSignature:
        return False
    return True


@bp.get("/github")
def github_login():
    if g.user is not None:
        return redirect(url_for("deployments.dashboard"))
    database = get_db()
    if not policy(database)["github"]:
        flash("Signing in with GitHub isn't turned on here.", "error")
        return redirect(url_for("auth.login"))
    callback = github_callback_url()
    next_url = safe_local_path(request.args.get("next"))
    if urlsplit(callback).netloc != request.host:
        return redirect(callback.rsplit("/github/", 1)[0] + url_for("accounts.github_login", next=next_url))
    nonce = secrets.token_urlsafe(16)
    session["github_signin_nonce"] = nonce
    session["post_login_next"] = next_url
    state = _serializer("webmanager-github-signin").dumps({"n": nonce})
    client_id, _secret = github.client(database)
    return redirect(f"{github.AUTHORIZE_URL}?" + urlencode({
        "client_id": client_id, "redirect_uri": callback, "scope": GITHUB_SCOPE, "state": state,
    }))


def _github_identity(token) -> tuple[dict, list[str]]:
    """(GitHub user, verified addresses, primary first)."""
    user = github._api("GET", "/user", token).json()
    emails = github._api("GET", "/user/emails", token).json()
    verified = [
        str(item["email"]).lower() for item in sorted(
            (item for item in emails if isinstance(item, dict) and item.get("verified") and item.get("email")),
            key=lambda item: not item.get("primary"))
    ] if isinstance(emails, list) else []
    return (user if isinstance(user, dict) else {}), verified


@callback_bp.get("/github/callback/signin")
def github_callback():
    database = get_db()
    login = redirect(url_for("auth.login"))
    try:
        state = _serializer("webmanager-github-signin").loads(request.args.get("state", ""), max_age=600)
    except BadSignature:
        flash("That GitHub sign-in expired. Try again.", "error")
        return login
    nonce = session.pop("github_signin_nonce", None)
    if not nonce or not isinstance(state, dict) or state.get("n") != nonce:
        flash("That GitHub sign-in wasn't started here. Try again.", "error")
        return login
    if request.args.get("error") or not policy(database)["github"]:
        flash("GitHub sign-in was cancelled.", "error")
        return login
    client_id, client_secret = github.client(database)
    code = request.args.get("code", "")
    if not code or len(code) > 200:
        abort(400)
    try:
        response = requests.post(github.TOKEN_URL, timeout=github.TIMEOUT, headers={"Accept": "application/json"},
                                 data={"client_id": client_id, "client_secret": client_secret, "code": code,
                                       "redirect_uri": github_callback_url()})
        token = (response.json() if response.ok else {}).get("access_token")
        if not isinstance(token, str) or not token:
            raise github.GitHubError("GitHub didn't let WebManager sign you in.")
        profile, verified = _github_identity(token)
    except (requests.RequestException, ValueError, github.GitHubError) as exc:
        flash(str(exc) if isinstance(exc, github.GitHubError) else "GitHub sign-in couldn't be completed.", "error")
        return login
    github_id = str(profile.get("id") or "")
    if not github_id:
        flash("GitHub didn't say who you are. Try again.", "error")
        return login
    from .auth import on_replica, replica_refusal

    if on_replica():
        # A replica is for super admins and never writes its own database:
        # only an admin whose account is already linked to this GitHub
        # account signs in; nothing is linked or created here.
        user = database.execute("SELECT * FROM users WHERE github_login_id = ?", (github_id,)).fetchone()
        if user is None:
            flash(replica_refusal() + " If you're an administrator, sign in with GitHub on the main server "
                  "first so your account is linked.", "error")
            return login
        if not user["is_admin"] or not user["is_active"]:
            flash(replica_refusal(), "error")
            return login
        return _sign_in(user["id"], session.get("post_login_next"))
    user = database.execute("SELECT * FROM users WHERE github_login_id = ?", (github_id,)).fetchone()
    if user is None:
        # An existing account with one of the GitHub-verified addresses.
        for email in verified:
            user = database.execute("SELECT * FROM users WHERE email = ? COLLATE NOCASE", (email,)).fetchone()
            if user is not None:
                if user["github_login_id"]:
                    user = None
                    continue
                forget_unproven_password(database, user)
                database.execute(
                    "UPDATE users SET github_login_id = ?, email_verified_at = COALESCE(email_verified_at, "
                    "CURRENT_TIMESTAMP) WHERE id = ?", (github_id, user["id"]))
                database.commit()
                break
    if user is None:
        if not verified:
            flash("Your GitHub account has no verified email address. Add one on GitHub and try again.", "error")
            return login
        if not may_create(database, verified[0]):
            flash("Sign-ups on this server are only for invited addresses. Ask an administrator.", "error")
            return login
        user_id = _create_user(database, verified[0], str(profile.get("name") or profile.get("login") or "")[:100],
                               "github", "github-sso-only", verified=True, github_id=github_id)
        database.commit()
        user = database.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not user["is_active"]:
        flash("This WebManager account has been disabled.", "error")
        return login
    return _sign_in(user["id"], session.get("post_login_next"))
