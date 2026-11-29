"""Sending email (sign-in and verification links, password resets, alerts,
feedback) the way a super admin chose under System → Settings → Email:

- **Built in**: WebManager's own mail server sends it straight to the
  recipient's mail server (mailserver.py): signed with DKIM, queued and
  retried. Only the From address is needed.
- **Another mail server**: through an SMTP server (a provider such as
  Fastmail, SES or Gmail, or one on the network), as before 2.14.

The settings live in the database (passwords and the DKIM key encrypted with
the server's key), so replicas get them too. Standard library only (smtplib).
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


def mode(database) -> str:
    from . import mailserver

    return mailserver.mode(database)


def configured(database) -> bool:
    values = settings(database)
    chosen = mode(database)
    if chosen == "builtin":
        return bool(values["smtp_from"])
    return bool(chosen == "smtp" and values["smtp_host"] and values["smtp_from"])


def save(database, form):
    """Store the email settings from a form: mail_mode "builtin", "smtp" or
    "off" (without it, as before 2.14: an outside server, a blank host turning
    email off). A blank password keeps the saved one. Raises ValueError."""
    from . import mailserver

    chosen = form.get("mail_mode")
    host = (form.get("smtp_host") or "").strip()
    if chosen == "off" or (chosen is None and not host):
        for key in KEYS:
            set_setting(database, key, None)
        set_setting(database, mailserver.MODE_SETTING, None)
        return
    if chosen == "builtin":
        sender = (form.get("smtp_from") or "").strip()
        if not EMAIL_RE.fullmatch(sender):
            raise ValueError("Enter the address emails come from, like webmanager@example.com. Its domain "
                             "must be one you control, for the DNS records below.")
        set_setting(database, "smtp_from", sender)
        set_setting(database, mailserver.MODE_SETTING, "builtin")
        mailserver.private_key(database, create=True)
        return
    if chosen not in (None, "smtp"):
        raise ValueError("Choose how WebManager sends email.")
    if not host:
        raise ValueError("Enter the mail server's host name, like smtp.example.com.")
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
    set_setting(database, mailserver.MODE_SETTING, "smtp")


def send(database, to: str, subject: str, body: str):
    """Send a plain-text email. Raises MailError with a readable reason.
    With the built-in mail server it's queued (and delivered in the
    background) rather than sent before this returns."""
    values = settings(database)
    if not configured(database):
        raise MailError("Email isn't set up on this server.")
    if not EMAIL_RE.fullmatch(to or "") or any(ch in to for ch in "\r\n"):
        raise MailError("That isn't an email address.")
    if any(ch in subject for ch in "\r\n"):
        subject = " ".join(subject.split())
    if mode(database) == "builtin":
        from . import mailserver

        mailserver.enqueue(database, to, subject, body)
        return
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
