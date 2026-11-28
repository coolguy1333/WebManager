"""Sending email (verification and password-reset links) through an SMTP
server a super admin sets up under System → Settings → Email.

The settings live in the database (the password encrypted with the
server's key), so replicas get them too. Standard library only (smtplib).
"""

import base64
import hashlib
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app

from .db import get_setting, set_setting

KEYS = ("smtp_host", "smtp_port", "smtp_security", "smtp_username", "smtp_password", "smtp_from")
SECURITY = ("starttls", "ssl", "none")
HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
EMAIL_RE = re.compile(r"^[^@\s<>\"',;]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,}$")
TIMEOUT = 15


class MailError(RuntimeError):
    pass


def _fernet() -> Fernet:
    digest = hashlib.sha256(b"webmanager-smtp:" + str(current_app.config["SECRET_KEY"]).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def settings(database) -> dict:
    values = {key: get_setting(database, key) or "" for key in KEYS}
    try:
        values["smtp_password"] = (
            _fernet().decrypt(values["smtp_password"].encode()).decode() if values["smtp_password"] else ""
        )
    except (InvalidToken, ValueError):
        values["smtp_password"] = ""
    return values


def configured(database) -> bool:
    values = settings(database)
    return bool(values["smtp_host"] and values["smtp_from"])


def save(database, form):
    """Store the SMTP settings from a form (a blank password keeps the saved
    one; a blank host turns email off). Raises ValueError."""
    host = (form.get("smtp_host") or "").strip()
    if not host:
        for key in KEYS:
            set_setting(database, key, None)
        return
    if not HOST_RE.fullmatch(host):
        raise ValueError("Enter the mail server's host name, like smtp.example.com.")
    try:
        port = int((form.get("smtp_port") or "587").strip())
    except ValueError:
        raise ValueError("The port must be a number, like 587.") from None
    if not 1 <= port <= 65535:
        raise ValueError("The port must be between 1 and 65535.")
    security = form.get("smtp_security") or "starttls"
    if security not in SECURITY:
        raise ValueError("Choose STARTTLS, SSL or none.")
    sender = (form.get("smtp_from") or "").strip()
    if not EMAIL_RE.fullmatch(sender):
        raise ValueError("Enter the address emails come from, like webmanager@example.com.")
    username = (form.get("smtp_username") or "").strip()
    if len(username) > 254 or any(ch in username for ch in "\r\n"):
        raise ValueError("That username isn't valid.")
    password = form.get("smtp_password") or ""
    if len(password) > 500 or any(ch in password for ch in "\r\n"):
        raise ValueError("That password isn't valid.")
    set_setting(database, "smtp_host", host)
    set_setting(database, "smtp_port", str(port))
    set_setting(database, "smtp_security", security)
    set_setting(database, "smtp_username", username or None)
    set_setting(database, "smtp_from", sender)
    if password:
        set_setting(database, "smtp_password", _fernet().encrypt(password.encode()).decode())
    elif not username:
        set_setting(database, "smtp_password", None)


def send(database, to: str, subject: str, body: str):
    """Send a plain-text email. Raises MailError with a readable reason."""
    values = settings(database)
    if not values["smtp_host"] or not values["smtp_from"]:
        raise MailError("Email isn't set up on this server.")
    if not EMAIL_RE.fullmatch(to or ""):
        raise MailError("That isn't an email address.")
    message = EmailMessage()
    message["From"] = formataddr(("WebManager", values["smtp_from"]))
    message["To"] = to
    message["Subject"] = subject
    message["Message-ID"] = make_msgid(domain=values["smtp_from"].rsplit("@", 1)[1])
    message.set_content(body)
    port = int(values["smtp_port"] or 587)
    context = ssl.create_default_context()
    try:
        if values["smtp_security"] == "ssl":
            client = smtplib.SMTP_SSL(values["smtp_host"], port, timeout=TIMEOUT, context=context)
        else:
            client = smtplib.SMTP(values["smtp_host"], port, timeout=TIMEOUT)
        with client:
            client.ehlo()
            if values["smtp_security"] == "starttls":
                client.starttls(context=context)
                client.ehlo()
            if values["smtp_username"]:
                client.login(values["smtp_username"], values["smtp_password"])
            client.send_message(message)
    except smtplib.SMTPAuthenticationError as exc:
        raise MailError("The mail server refused the username or password.") from exc
    except smtplib.SMTPException as exc:
        raise MailError(f"The mail server refused the email: {exc.__class__.__name__}.") from exc
    except (OSError, ssl.SSLError) as exc:
        raise MailError(f"Couldn't reach the mail server ({exc.__class__.__name__}).") from exc
