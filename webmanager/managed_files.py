"""Files WebManager writes for itself and for the Nginx it runs.

WebManager runs as its own user (``webmanager`` on a Debian install) and owns
its data folder. Anything started as root that writes there (a one-off Python
script, ``sudo python run.py``) used to leave root-owned files behind: a
managed Nginx config created by root (mode 644, owner root) can't be rewritten
by the service any more, so every later change failed with "Permission
denied" and apps went 503.

So files are written to a temporary file in the same folder and moved over the
old one. That needs write access to the folder, not to the file, so it also
repairs a file root left behind. Started as root, what is written is handed to
the folder's owner, and ``drop_to_data_owner`` lets an entry point switch to
that user before it touches anything.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path

# Nginx (started by WebManager, so the same user) only needs to read them.
MANAGED_FILE_MODE = 0o640


def running_as_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def data_owner(path: str | os.PathLike) -> tuple[int, int] | None:
    """(uid, gid) of the folder, or None when it doesn't exist."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_uid, info.st_gid


def owned_by_someone_else(path: str | os.PathLike) -> bool:
    """True when this process runs as root but the folder belongs to another
    user (WebManager's data folder on a real install)."""
    owner = data_owner(path)
    return running_as_root() and owner is not None and owner[0] != 0


def _hand_to_folder_owner(fd: int, folder: Path) -> None:
    if not running_as_root():
        return
    owner = data_owner(folder)
    if owner is not None and owner != (0, 0):
        os.fchown(fd, *owner)


def write_managed_file(path: str | os.PathLike, text: str, mode: int = MANAGED_FILE_MODE) -> None:
    """Replace ``path`` with ``text`` in one step: readers never see half a
    file, and the result belongs to this process's user (or, as root, to the
    folder's owner) with ``mode``, whoever owned the old file."""
    path = Path(path)
    folder = path.parent
    # A name that no "*.conf" pattern matches, so Nginx never includes it.
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            _hand_to_folder_owner(handle.fileno(), folder)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def ensure_directory(path: str | os.PathLike) -> None:
    """mkdir -p; folders created as root go to the owner of the closest
    folder that already existed."""
    path = Path(path)
    missing = []
    existing = path
    while not existing.exists() and existing != existing.parent:
        missing.append(existing)
        existing = existing.parent
    path.mkdir(parents=True, exist_ok=True)
    if missing and running_as_root():
        owner = data_owner(existing)
        if owner is not None and owner != (0, 0):
            for folder in reversed(missing):
                os.chown(folder, *owner)


def remove_stale_temporary_files(folder: str | os.PathLike, older_than: float = 300.0) -> None:
    """Temporary files a write left behind when its process was killed (old
    enough that no write can still be using them)."""
    import time

    cutoff = time.time() - older_than
    for leftover in Path(folder).glob(".*.tmp"):
        with contextlib.suppress(OSError):
            if leftover.stat().st_mtime < cutoff:
                leftover.unlink()


def drop_to_data_owner(data_dir: str | os.PathLike) -> str | None:
    """Started as root while the data folder belongs to another user: become
    that user (and its groups) for the rest of the process. Returns the user
    name it switched to, or None when nothing changed."""
    if not owned_by_someone_else(data_dir):
        return None
    import pwd

    uid, gid = data_owner(data_dir)
    try:
        entry = pwd.getpwuid(uid)
    except KeyError:
        name, home = None, None
    else:
        name, home, gid = entry.pw_name, entry.pw_dir, entry.pw_gid
    if name:
        os.initgroups(name, gid)
    else:
        os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    if home:
        os.environ["HOME"] = home
    if name:
        os.environ["USER"] = os.environ["LOGNAME"] = name
    return name or str(uid)
