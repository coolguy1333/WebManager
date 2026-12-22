"""Automatic, safe housekeeping so the server's disk doesn't fill up.

Only leftovers are removed; running apps, stopped apps (their containers,
images and volumes) and everything under an app's /data are never touched.

- Container build cache that no build uses (older than a day; all of it when
  the disk is getting full).
- Dangling images (untagged leftovers of rebuilt apps).
- Stopped containers that are not WebManager apps (``webmanager-app-*``).
- Data-sync snapshots (``wm-data-snapshot-*``, ``wm-app-backup-*``) in the
  temporary folder that are over an hour old.
- App build logs older than ``LOG_KEEP_DAYS``.
"""

import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

ROUTINE_SECONDS = 24 * 3600
LOW_FREE_PERCENT = 20
LOG_KEEP_DAYS = 60
SNAPSHOT_MAX_AGE = 3600
SNAPSHOT_PREFIXES = ("wm-data-snapshot-", "wm-app-backup-")
APP_CONTAINER_PREFIX = "webmanager-app-"
BUILDER_CONTAINER_PREFIX = "buildx_buildkit_"


def free_percent(path) -> float:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return 100.0
    return 100 * usage.free / usage.total if usage.total else 100.0


def _docker(binary, arguments, timeout=600):
    try:
        result = subprocess.run([binary, *arguments], capture_output=True, text=True,
                                timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def _reclaimed(output) -> str:
    for line in (output or "").splitlines():
        if line.lower().startswith("total reclaimed space"):
            return line.split(":", 1)[-1].strip()
    return ""


def clean_containers(binary, aggressive=False, runtime=None) -> list[str]:
    """Prune build cache, dangling images and foreign stopped containers.
    runtime (apps.ContainerRuntime): also the cache of its limited builder."""
    done = []
    if not binary:
        return done
    cache = ["builder", "prune", "-f"] + ([] if aggressive else ["--filter", "until=24h"])
    out = _docker(binary, cache)
    if out is not None and _reclaimed(out) not in ("", "0B"):
        done.append(f"build cache {_reclaimed(out)}")
    if runtime is not None:
        try:
            out = runtime.prune_builder_cache(aggressive)
        except Exception:  # noqa: BLE001 - the rest of the cleanup still runs
            out = None
        if out and _reclaimed(out) not in ("", "0B"):
            done.append(f"limited build cache {_reclaimed(out)}")
    out = _docker(binary, ["image", "prune", "-f"])
    if out is not None and _reclaimed(out) not in ("", "0B"):
        done.append(f"dangling images {_reclaimed(out)}")
    listing = _docker(binary, ["ps", "-a", "--filter", "status=exited", "--filter", "status=dead",
                               "--filter", "status=created", "--format", "{{.Names}}"], timeout=60)
    # Not the apps, and not a stopped image builder (it is started again when needed).
    stale = [name for name in (listing or "").split()
             if not name.startswith((APP_CONTAINER_PREFIX, BUILDER_CONTAINER_PREFIX))]
    if stale and _docker(binary, ["rm", *stale], timeout=120) is not None:
        done.append(f"{len(stale)} stopped container(s)")
    return done


def clean_files(log_root, temp_dir=None, now=None) -> list[str]:
    """Old sync snapshots in the temp folder and old app logs."""
    now = now or time.time()
    done = []
    temp = Path(temp_dir or tempfile.gettempdir())
    freed = 0
    try:
        entries = list(temp.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        if not entry.name.startswith(SNAPSHOT_PREFIXES) or entry.is_symlink():
            continue
        try:
            if now - entry.stat().st_mtime < SNAPSHOT_MAX_AGE:
                continue
            if entry.is_dir():
                freed += sum(f.stat().st_size for f in entry.rglob("*") if f.is_file())
                shutil.rmtree(entry, ignore_errors=True)
            else:
                freed += entry.stat().st_size
                entry.unlink()
        except OSError:
            continue
    if freed:
        done.append(f"old sync snapshots {freed // (1024 * 1024)} MB")
    logs = Path(log_root) if log_root else None
    if logs and logs.is_dir():
        removed = 0
        for entry in logs.rglob("*.log"):
            try:
                if entry.is_file() and not entry.is_symlink() and now - entry.stat().st_mtime > LOG_KEEP_DAYS * 86400:
                    entry.unlink()
                    removed += 1
            except OSError:
                continue
        if removed:
            done.append(f"{removed} old log file(s)")
    return done


def run(binary, log_root, data_path, aggressive=False, temp_dir=None, runtime=None) -> dict:
    before = free_percent(data_path)
    done = clean_files(log_root, temp_dir) + clean_containers(binary, aggressive, runtime)
    return {"done": done, "free_before": before, "free_after": free_percent(data_path)}


def summary(result) -> str:
    items = ", ".join(result["done"]) or "nothing to remove"
    return f"{items}. Free space {result['free_before']:.0f}% -> {result['free_after']:.0f}%."


if __name__ == "__main__":  # manual run: python -m webmanager.cleanup [--all]
    import sys

    outcome = run(shutil.which("docker"), None, "/var/lib/webmanager", aggressive="--all" in sys.argv)
    print(json.dumps(outcome, indent=2))
