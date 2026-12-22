"""WebManager settings a super admin can change on the System page.

Only the settings listed here can be changed from the web; everything else in
/etc/webmanager/webmanager.env (secrets, addresses, the replica setup, the
Google client) stays a shell-only change. The web app never writes the file:
it files a request (server_control.request_settings) and the root helper
``webmanager-control`` (deploy/debian/control.sh) checks it again with this
same module, run as a script, writes the file, restarts WebManager and puts
the old file back if WebManager doesn't come up.

Standard library only: the root helper runs this file with the system Python.
Set WEBMANAGER_DASHBOARD_SETTINGS=0 in the file to turn this off.
"""

import json
import os
import re
import sys
import tempfile

# Values end up in a file that shell scripts have read (and a person may
# still `source`), so only plain characters are ever written: no quotes,
# spaces, $ ` & | ; < > ( ) { } * or anything else a shell treats specially.
DOMAIN_PATTERN = r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+"
DOMAIN_RE = re.compile(rf"^{DOMAIN_PATTERN}$")
# Local part: letters, digits and . _ + -, not starting or ending with a dot,
# no two dots in a row. Domain: as DOMAIN_RE.
EMAIL_RE = re.compile(r"^[a-z0-9_+-]+(?:\.[a-z0-9_+-]+)*@" + DOMAIN_PATTERN + "$")
# Every value normalize() can return. apply_to_file refuses anything else.
SAFE_VALUE_RE = re.compile(r"^[A-Za-z0-9@._+,-]*$")
MAX_REQUEST_BYTES = 16 * 1024


def _setting(key, label, kind, help_text, group, *, config=None, low=None, high=None, choices=None, apps=False,
             optional=False):
    # optional: a number that may be left empty (WebManager then decides).
    return {
        "key": key, "label": label, "kind": kind, "help": help_text, "group": group,
        "config": config, "low": low, "high": high, "choices": choices, "apps": apps, "optional": optional,
    }


SETTINGS = [
    _setting("WEBMANAGER_GOOGLE_ALLOWED_EMAILS", "Allowed Google emails", "emails",
             "Only these accounts and the domains below can sign in (or sign up). "
             "Both empty: only existing accounts.",
             "Sign-in and security", config="GOOGLE_ALLOWED_EMAILS"),
    _setting("WEBMANAGER_GOOGLE_ALLOWED_DOMAINS", "Allowed Google Workspace domains", "domains",
             "For example example.com.", "Sign-in and security", config="GOOGLE_ALLOWED_DOMAINS"),
    _setting("WEBMANAGER_SESSION_COOKIE_SECURE", "Secure sign-in cookies", "flag",
             "Only send the sign-in cookie over https. Turn on if the dashboard is always opened over https.",
             "Sign-in and security", config="SESSION_COOKIE_SECURE"),
    _setting("WEBMANAGER_TRUST_PROXY", "Behind a proxy on this machine", "flag",
             "Trust X-Forwarded-* headers from the local Nginx (the normal setup).",
             "Sign-in and security", config="TRUST_PROXY"),
    _setting("WEBMANAGER_SITE_PUBLIC_SCHEME", "Sites are served over", "choice",
             "https if visitors use https (for example through Cloudflare Tunnel). "
             "Running apps need a restart to pick it up.",
             "Sites", config="SITE_PUBLIC_SCHEME", choices=("http", "https")),
    _setting("WEBMANAGER_AUTO_REFRESH_ENABLED", "Scheduled source update checks", "flag",
             "Check Git sources for updates on their schedules.", "Sites", config="AUTO_REFRESH_ENABLED"),
    _setting("WEBMANAGER_LAN_GIT_HOSTS", "Allowed LAN Git hosts", "hosts",
             "Git servers on your private network that everyone may use, for example gitea.lan "
             "or 192.168.1.20. Super admins can use any.", "Sites", config="LAN_GIT_HOSTS"),
    _setting("WEBMANAGER_MAX_REPOSITORY_MB", "Largest Git source (MB)", "int",
             "Bigger repositories are refused.", "Sites", config="MAX_REPOSITORY_BYTES", low=1, high=102400),
    _setting("WEBMANAGER_BACKUPS_ENABLED", "Daily backups", "flag",
             "Back up the database, keys and settings every day.", "Backups and watchdog", config="BACKUPS_ENABLED"),
    _setting("WEBMANAGER_BACKUP_KEEP", "Backups to keep", "int", "Older ones are deleted.",
             "Backups and watchdog", config="BACKUP_KEEP", low=1, high=365),
    _setting("WEBMANAGER_WATCHDOG_ENABLED", "Watchdog", "flag",
             "Restart what died and track uptime.", "Backups and watchdog", config="WATCHDOG_ENABLED"),
    _setting("WEBMANAGER_APP_DEFAULT_MEMORY_MB", "Default memory per app (MB)", "int", "For new apps.",
             "App limits", config="APP_DEFAULT_MEMORY_MB", low=32, high=262144, apps=True),
    _setting("WEBMANAGER_APP_CPUS", "Default CPUs per app", "float", "For new apps, for example 0.5.",
             "App limits", config="APP_CPUS", low=0.05, high=256, apps=True),
    _setting("WEBMANAGER_APP_MAX_MEMORY_MB", "Most memory an owner may give an app (MB)", "int",
             "Super admins can go up to what the machine has.", "App limits", config="APP_MAX_MEMORY_MB",
             low=32, high=262144, apps=True),
    _setting("WEBMANAGER_APP_MAX_CPUS", "Most CPUs an owner may give an app", "float", "",
             "App limits", config="APP_MAX_CPUS", low=0.05, high=256, apps=True),
    _setting("WEBMANAGER_APP_START_TIMEOUT", "App start timeout (seconds)", "int",
             "How long an app may take to start answering.", "App limits", config="APP_START_TIMEOUT",
             low=10, high=900, apps=True),
    _setting("WEBMANAGER_APP_BUILD_MEMORY_MB", "Memory for building apps (MB)", "int",
             "What all image builds together may use, so a heavy build can't starve the running apps. "
             "Empty: 60% of the machine's memory. 0: no limit.", "App limits", config="APP_BUILD_MEMORY_MB",
             low=0, high=262144, apps=True, optional=True),
    _setting("WEBMANAGER_APP_BUILD_CPUS", "CPUs for building apps", "float",
             "Empty: all but half a core. 0: no limit.", "App limits", config="APP_BUILD_CPUS",
             low=0, high=256, apps=True, optional=True),
]
# Never on the Settings form: a replica copies these from its primary
# (config_sync.py) so it can take over Google sign-in when promoted.
SYNC_ONLY_SETTINGS = [
    _setting("WEBMANAGER_GOOGLE_CLIENT_ID", "Google client ID", "google_client_id", "", "Sign-in and security",
             config="GOOGLE_CLIENT_ID"),
    _setting("WEBMANAGER_GOOGLE_CLIENT_SECRET", "Google client secret", "secret", "", "Sign-in and security",
             config="GOOGLE_CLIENT_SECRET"),
]
# A one-word LAN host name (gitea), besides full names and IPv4 addresses.
HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _is_ipv4(text: str) -> bool:
    parts = text.split(".")
    return len(parts) == 4 and all(part.isdigit() and len(part) <= 3 and int(part) <= 255 for part in parts)


GOOGLE_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,120}\.apps\.googleusercontent\.com$")
SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{1,200}$")
BY_KEY = {setting["key"]: setting for setting in SETTINGS + SYNC_ONLY_SETTINGS}


SYNC_SOURCE = "replica-sync"


def normalize(key: str, raw, allow_sync_only: bool = False) -> str:
    """The value as it goes into the file. Raises ValueError with a message.
    The Google client (SYNC_ONLY_SETTINGS) is never changed from the
    dashboard: only a replica copying its primary passes allow_sync_only."""
    setting = BY_KEY.get(key)
    if setting is None or (setting in SYNC_ONLY_SETTINGS and not allow_sync_only):
        raise ValueError(f"{key} can't be changed from the dashboard.")
    value = str(raw if raw is not None else "").strip()
    label = setting["label"]
    kind = setting["kind"]
    if kind == "flag":
        if value.lower() in {"1", "true", "on", "yes"}:
            return "1"
        if value.lower() in {"0", "false", "off", "no", ""}:
            return "0"
        raise ValueError(f"{label}: use on or off.")
    if kind == "choice":
        if value.lower() in setting["choices"]:
            return value.lower()
        raise ValueError(f"{label}: choose {' or '.join(setting['choices'])}.")
    if kind == "google_client_id":
        if value and not GOOGLE_CLIENT_ID_RE.fullmatch(value):
            raise ValueError(f"{label}: not a Google OAuth client ID.")
        return value
    if kind == "secret":
        if value and not SECRET_RE.fullmatch(value):
            raise ValueError(f"{label}: only letters, digits, - and _ are allowed.")
        return value
    if kind in ("int", "float"):
        if not value and setting["optional"]:
            return ""
        try:
            number = int(value) if kind == "int" else float(value)
        except ValueError:
            raise ValueError(f"{label}: enter a number.") from None
        if not setting["low"] <= number <= setting["high"]:
            raise ValueError(f"{label}: must be between {setting['low']:g} and {setting['high']:g}.")
        return str(number) if kind == "int" else f"{number:g}"
    items = []
    for item in value.replace(";", ",").replace(" ", ",").split(","):
        item = item.strip().lower()
        if not item or item in items:
            continue
        if kind == "hosts":
            item = item.rstrip(".")
            numeric = re.fullmatch(r"[0-9.]+", item) is not None
            if len(item) <= 253 and (_is_ipv4(item) if numeric else HOST_LABEL_RE.fullmatch(item) or DOMAIN_RE.fullmatch(item)):
                if item not in items:
                    items.append(item)
                continue
            raise ValueError(f"{label}: {item} isn't a host name or IPv4 address.")
        pattern = EMAIL_RE if kind == "emails" else DOMAIN_RE
        if len(item) > 254 or not pattern.fullmatch(item):
            raise ValueError(f"{label}: {item} isn't a valid {'email address' if kind == 'emails' else 'domain'}.")
        items.append(item)
    if len(items) > 200:
        raise ValueError(f"{label}: at most 200 entries.")
    return ",".join(items)


def validate(changes, allow_sync_only: bool = False) -> dict:
    """{key: file value} for a request. Raises ValueError."""
    if not isinstance(changes, dict) or not changes:
        raise ValueError("No settings were given.")
    values = {key: normalize(key, value, allow_sync_only) for key, value in changes.items()}
    for key, value in values.items():
        # The last safety net: whatever the rules above allow, nothing but
        # these characters ever reaches the file.
        if not SAFE_VALUE_RE.fullmatch(value):
            raise ValueError(f"{BY_KEY[key]['label']}: only letters, digits and @ . _ + - , are allowed.")
    return values


def current_values(config, include_sync_only=False) -> dict:
    """{key: file value} as the running WebManager has them (with the
    sync-only Google client only when asked: never shown on a page)."""
    values = {}
    for setting in SETTINGS + (SYNC_ONLY_SETTINGS if include_sync_only else []):
        value = config.get(setting["config"])
        if setting["key"] == "WEBMANAGER_MAX_REPOSITORY_MB":
            value = int(value or 0) // (1024 * 1024)
        elif setting["kind"] == "flag":
            value = "1" if value else "0"
        try:
            values[setting["key"]] = normalize(setting["key"], value, allow_sync_only=True)
        except ValueError:
            values[setting["key"]] = str(value if value is not None else "")
    return values


def apply_to_file(path: str, changes: dict) -> list[str]:
    """Write the changes into the settings file, keeping everything else
    (other settings, comments, order, owner and mode). Returns the keys whose
    value changed. A replica copying its primary files
    {"source": "replica-sync", "changes": {...}}, which may also hold the
    Google client; anything else is a plain {key: value} from the dashboard."""
    allow_sync_only = False
    if isinstance(changes, dict) and changes.get("source") == SYNC_SOURCE and set(changes) == {"source", "changes"}:
        changes, allow_sync_only = changes["changes"], True
    changes = validate(changes, allow_sync_only)
    for key, value in changes.items():  # validate() checked this; never skip it
        if key not in BY_KEY or not SAFE_VALUE_RE.fullmatch(value):
            raise ValueError(f"{key}: refused.")
    with open(path, encoding="utf-8") as handle:
        lines = handle.read().splitlines()
    changed, seen = [], set()
    output = []
    for line in lines:
        key, sep, old = line.partition("=")
        key = key.strip()
        if sep and key in changes and not line.lstrip().startswith("#"):
            if key in seen:
                continue  # a later duplicate would override the new value
            seen.add(key)
            if old.strip().strip("'\"") != changes[key]:
                changed.append(key)
            output.append(f"{key}={changes[key]}")
        else:
            output.append(line)
    for key, value in changes.items():
        if key not in seen:
            output.append(f"{key}={value}")
            changed.append(key)
    status = os.stat(path)
    descriptor, temporary = tempfile.mkstemp(prefix=".webmanager.env.", dir=os.path.dirname(path))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write("\n".join(output) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, status.st_mode & 0o7777)
        if os.geteuid() == 0:
            os.chown(temporary, status.st_uid, status.st_gid)
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise
    return changed


def main(argv) -> int:
    """webmanager-control runs: settings_editor.py apply REQUEST_FILE ENV_FILE"""
    if len(argv) != 4 or argv[1] != "apply":
        print("usage: settings_editor.py apply REQUEST_FILE ENV_FILE", file=sys.stderr)
        return 2
    try:
        with open(argv[2], encoding="utf-8") as handle:
            text = handle.read(MAX_REQUEST_BYTES + 1)
        if len(text) > MAX_REQUEST_BYTES:
            raise ValueError("The request is too large.")
        try:
            request = json.loads(text)
        except ValueError:
            raise ValueError("The request was not understood.") from None
        changed = apply_to_file(argv[3], request)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(", ".join(changed))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
