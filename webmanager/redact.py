"""Making text safe to send or show outside WebManager (the status feed,
notifications): no user:pass@ in URLs, no values after token=, key=,
password= or secret=, no terminal colour codes, and long texts cut short."""

import re

_URL_CREDENTIALS_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@")
_SECRET_VALUE_RE = re.compile(r"(?i)\b(token|key|password|secret)=[^\s&;,'\"]+")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")


def scrub(text, limit: int | None = None, hide=()) -> str | None:
    """``text`` without credentials, secret values or ANSI codes, every
    string in ``hide`` (like a repository's address) replaced, and cut to
    ``limit`` characters."""
    if text is None:
        return None
    text = _ANSI_RE.sub("", str(text))
    for value in hide:
        if value:
            text = text.replace(str(value), "[hidden]")
    text = _URL_CREDENTIALS_RE.sub(r"\1", text)
    text = _SECRET_VALUE_RE.sub(lambda match: f"{match.group(1)}=***", text)
    if limit is not None and len(text) > limit:
        text = text[: limit - 1] + "…"
    return text
