"""Traffic reports from the site gateway's access log.

Reading every log on every page load is what made Analytics slow: the logs
change with every visit to any site, so a cached answer was never reused, and
a busy server's 30-day report re-read tens of megabytes each time (while a
32 MB cap could still cover less than a day). Instead the logs are read once
into running totals per hostname and day, and after that only the lines added
since. A log file is recognised by its first line, which stays the same when
logrotate copies it to access.log.1 (copytruncate) and later compresses it to
access.log.2.gz, so nothing is counted twice and a finished file is never read
again. A background thread keeps the totals current (keep_index_fresh).
"""

import gzip
import ipaddress
import json
import re
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Reports go back at most this far (the longest period on the Analytics page).
MAX_DAYS = 90
# The most log read when the index is first built (newest first); after that
# only new lines are read.
MAX_LOG_BYTES = 512 * 1024 * 1024
# Top pages are kept per hostname and day; beyond this many the rarest go.
MAX_PATHS_PER_BUCKET = 400
# Paths come from visitors; longer ones are cut (they are only shown).
MAX_PATH_LENGTH = 200
# Distinct visitors remembered per hostname and day. The address comes from a
# header clients can set, so it is bounded: past this, a day shows "5000+".
MAX_VISITORS_PER_BUCKET = 5000
# Logs are read this much at a time, never all at once.
READ_CHUNK_BYTES = 8 * 1024 * 1024
# The System page's health check visits each site; that is not traffic.
HEALTH_PROBE_AGENT = "webmanager-health"
_ROTATED_SUFFIX_RE = re.compile(r"\.(\d+)(?:\.gz)?")
_indexes: dict = {}
_indexes_lock = threading.Lock()


def _log_files(path: Path) -> list[Path]:
    """Today's log, then the rotated ones newest first (access.log.1,
    access.log.2.gz, ...)."""
    rotated = []
    try:
        for candidate in path.parent.glob(path.name + ".*"):
            match = _ROTATED_SUFFIX_RE.fullmatch(candidate.name[len(path.name):])
            if match and candidate.is_file():
                rotated.append((int(match.group(1)), candidate))
    except OSError:
        pass
    return ([path] if path.is_file() else []) + [file for _, file in sorted(rotated)]


class _Bucket:
    """One hostname's traffic on one day."""

    __slots__ = ("requests", "bytes", "errors", "statuses", "paths", "visitors")

    def __init__(self):
        self.requests = 0
        self.bytes = 0
        self.errors = 0
        self.statuses = Counter()
        self.paths = Counter()
        self.visitors = set()


def _identity(file: Path) -> bytes | None:
    """A log file's first line, or None while it has no complete line."""
    try:
        opener = gzip.open if file.suffix == ".gz" else open
        with opener(file, "rb") as handle:
            line = handle.readline(4096)
    except (OSError, EOFError, gzip.BadGzipFile):
        return None
    # A first line longer than that still identifies the file by its start.
    return line if line.endswith(b"\n") or len(line) >= 4096 else None


def _day_of(stamp) -> str | None:
    """The UTC day (YYYY-MM-DD) of an ISO 8601 time from the log."""
    if not isinstance(stamp, str) or len(stamp) < 10:
        return None
    if stamp.endswith(("+00:00", "Z")):
        return stamp[:10]
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).date().isoformat()


def _visitor_address(value) -> str | None:
    """The first address in X-Forwarded-For, if it really is an IP address."""
    first = str(value or "").split(",", 1)[0].strip()
    if not first or len(first) > 45:
        return None
    try:
        return str(ipaddress.ip_address(first))
    except ValueError:
        return None


def _day_keys(days: int) -> list[str]:
    now = datetime.now(timezone.utc)
    return [(now - timedelta(days=offset)).date().isoformat() for offset in range(days - 1, -1, -1)]


class TrafficIndex:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.buckets: dict[tuple[str, str], _Bucket] = {}
        # first line -> {"offset": bytes read so far, "complete": a rotated file read to its end}
        self.files: dict[bytes, dict] = {}
        self.bytes_read = 0  # how much the last refresh read (tests check it)
        self.files_read: list[Path] = []
        # Only these hostnames are counted: the ones that belong to a site.
        # The tunnel sends every name under a domain here, so a flood of
        # made-up subdomains must not each get totals kept for 90 days.
        self.allowed: frozenset = frozenset()

    # -- reading ----------------------------------------------------------
    def refresh(self, hostnames=None):
        """Read what's new. ``hostnames``: every hostname that belongs to a
        site now (lines for any other host are skipped, and totals kept for
        hosts that no longer belong to a site are dropped)."""
        with self.lock:
            if hostnames is not None:
                self.allowed = frozenset(name.lower() for name in hostnames)
                for key in [key for key in self.buckets if key[0] not in self.allowed]:
                    del self.buckets[key]
            self._refresh()

    def _refresh(self):
        now = datetime.now(timezone.utc)
        window_start = now - timedelta(days=MAX_DAYS)
        cutoff_day = window_start.date().isoformat()
        budget = MAX_LOG_BYTES
        self.bytes_read = 0
        self.files_read = []
        seen = set()
        for position, file in enumerate(_log_files(self.path)):
            if budget <= 0:
                break
            if position:
                try:
                    if file.stat().st_mtime < window_start.timestamp():
                        break  # this one and every older one is before the window
                except OSError:
                    continue
            identity = _identity(file)
            if identity is None:
                continue
            seen.add(identity)
            state = self.files.get(identity)
            if state is not None and state["complete"]:
                continue
            self.files_read.append(file)
            consumed, end, at_end = self._read(file, state["offset"] if state else None, budget, cutoff_day)
            budget -= consumed
            self.bytes_read += consumed
            # A rotated log no longer grows, so it's done once read to its
            # end; a read the byte budget cut short carries on next time.
            self.files[identity] = {"offset": end, "complete": position > 0 and at_end}
        for identity in [identity for identity in self.files if identity not in seen]:
            del self.files[identity]  # rotated away for good
        for key in [key for key in self.buckets if key[1] < cutoff_day]:
            del self.buckets[key]

    def _read(self, file: Path, offset, budget: int, cutoff_day: str) -> tuple[int, int, bool]:
        """Read whole new lines from ``offset`` (None: never read before, so
        the newest ``budget`` bytes), READ_CHUNK_BYTES at a time. Returns
        (bytes read, new offset, whether it reached the end of the file)."""
        try:
            gz = file.suffix == ".gz"
            handle = gzip.open(file, "rb") if gz else file.open("rb")
        except OSError:
            return 0, offset or 0, False
        with handle:
            try:
                if gz:
                    skipped = 0
                    while offset and skipped < offset:
                        chunk = handle.read(min(READ_CHUNK_BYTES, offset - skipped))
                        if not chunk:
                            break
                        skipped += len(chunk)
                    start = offset or 0
                else:
                    size = handle.seek(0, 2)
                    start = offset if offset is not None else max(0, size - budget)
                    if start > size:
                        start = 0  # truncated in place since the last read
                    handle.seek(start)
                    if offset is None and start:
                        start += len(handle.readline())  # begin at a whole line
                consumed = 0
                pending = b""
                at_end = False
                while consumed + len(pending) < budget:
                    chunk = handle.read(min(READ_CHUNK_BYTES, budget - consumed - len(pending)))
                    if not chunk:
                        at_end = True
                        break
                    data = pending + chunk
                    last = data.rfind(b"\n")
                    if last < 0:
                        pending = data
                        continue
                    for line in data[: last + 1].splitlines():
                        self._ingest(line, cutoff_day)
                    consumed += last + 1
                    pending = data[last + 1:]
                    if len(pending) > READ_CHUNK_BYTES:
                        break  # a "line" this long isn't a log line
            except (OSError, EOFError, gzip.BadGzipFile):
                return 0, offset or 0, False
        return consumed, start + consumed, at_end

    def _ingest(self, line: bytes, cutoff_day: str):
        try:
            record = json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(record, dict) or record.get("agent") == HEALTH_PROBE_AGENT:
            return
        host = str(record.get("host", "")).lower()
        if host not in self.allowed:
            return  # not a site's hostname (or a made-up one)
        day = _day_of(record.get("time"))
        if day is None or day < cutoff_day:
            return
        bucket = self.buckets.get((host, day))
        if bucket is None:
            bucket = self.buckets[(host, day)] = _Bucket()
        status = str(record.get("status", "unknown"))
        try:
            size = int(record.get("bytes", 0))
        except (TypeError, ValueError):
            size = 0
        bucket.requests += 1
        bucket.bytes += size
        bucket.statuses[status] += 1
        if status[:1] in {"4", "5"}:
            bucket.errors += 1
        path = str(record.get("uri", "/")).split("?", 1)[0].split("#", 1)[0][:MAX_PATH_LENGTH] or "/"
        bucket.paths[path] += 1
        if len(bucket.paths) > MAX_PATHS_PER_BUCKET:
            bucket.paths = Counter(dict(bucket.paths.most_common(MAX_PATHS_PER_BUCKET // 2)))
        if len(bucket.visitors) < MAX_VISITORS_PER_BUCKET:
            visitor = _visitor_address(record.get("client"))
            if visitor is not None:
                bucket.visitors.add(visitor)

    # -- reports ----------------------------------------------------------
    def report(self, site_hostnames: dict, days: int) -> dict:
        """Overall totals, a per-site breakdown and zero-filled daily series
        for ``site_hostnames`` (site id -> the hostnames it answers on)."""
        day_keys = _day_keys(days)
        host_to_site = {
            hostname.lower(): site_id for site_id, hostnames in site_hostnames.items() for hostname in hostnames
        }
        daily = dict.fromkeys(day_keys, 0)
        daily_by_site = {site_id: dict.fromkeys(day_keys, 0) for site_id in site_hostnames}
        per_site = {
            site_id: {"requests": 0, "bytes": 0, "visitors": set(), "errors": 0} for site_id in site_hostnames
        }
        visitors, paths, statuses = set(), Counter(), Counter()
        requests = transferred = 0
        with self.lock:
            for (host, day), bucket in self.buckets.items():
                site_id = host_to_site.get(host)
                if site_id is None or day not in daily:
                    continue
                requests += bucket.requests
                transferred += bucket.bytes
                daily[day] += bucket.requests
                daily_by_site[site_id][day] += bucket.requests
                visitors |= bucket.visitors
                paths.update(bucket.paths)
                statuses.update(bucket.statuses)
                site = per_site[site_id]
                site["requests"] += bucket.requests
                site["bytes"] += bucket.bytes
                site["errors"] += bucket.errors
                site["visitors"] |= bucket.visitors
        status_groups = Counter()
        for status, count in statuses.items():
            status_groups[f"{status[:1]}xx" if status[:1].isdigit() else "other"] += count
        return {
            "days": days,
            "requests": requests,
            "visitors": len(visitors),
            "bytes": transferred,
            "errors": status_groups.get("4xx", 0) + status_groups.get("5xx", 0),
            "daily": [(day, daily[day]) for day in day_keys],
            "daily_max": max(daily.values(), default=0),
            "daily_by_site": {
                site_id: [(day, series[day]) for day in day_keys] for site_id, series in daily_by_site.items()
            },
            "status_groups": sorted(status_groups.items()),
            "statuses": sorted(statuses.items()),
            "top_paths": paths.most_common(10),
            "per_site": {
                site_id: {
                    "requests": values["requests"], "bytes": values["bytes"],
                    "visitors": len(values["visitors"]), "errors": values["errors"],
                }
                for site_id, values in per_site.items()
            },
        }


def _index_for(path) -> TrafficIndex:
    key = str(Path(path))
    with _indexes_lock:
        index = _indexes.get(key)
        if index is None:
            index = _indexes[key] = TrafficIndex(Path(path))
        return index


def all_site_hostnames(database) -> set[str]:
    """Every hostname that belongs to a site right now."""
    from .domains import site_hostnames

    names = set()
    for site in database.execute("SELECT * FROM sites").fetchall():
        names.update(name.lower() for name in site_hostnames(database, site))
    return names


def _known_hostnames(site_hostnames: dict) -> set[str]:
    """The hostnames to index: every site's, from the database when there is
    an app to ask, else (a report outside the app) the ones asked about."""
    from flask import has_app_context

    if has_app_context():
        from .db import get_db

        return all_site_hostnames(get_db())
    return {name for names in site_hostnames.values() for name in names}


def aggregate_analytics(log_path, site_hostnames: dict, days: int = 30) -> dict:
    """Traffic for several sites over the last ``days`` days. Only log lines
    added since the last report are read."""
    index = _index_for(log_path)
    index.refresh(_known_hostnames(site_hostnames))
    return index.report(site_hostnames, days)


def site_analytics(log_path, hostname, days: int = 30) -> dict:
    """One site's traffic: totals, top pages, exact status codes, and the
    days that had any."""
    hostnames = [hostname] if isinstance(hostname, str) else list(hostname)
    data = aggregate_analytics(log_path, {0: hostnames}, days)
    daily_rows = [(day, count) for day, count in data["daily"] if count]
    return {
        "days": days,
        "requests": data["requests"],
        "visitors": data["visitors"],
        "bytes": data["bytes"],
        "top_paths": data["top_paths"][:8],
        "statuses": data["statuses"],
        "daily": daily_rows,
        "daily_max": max((count for _, count in daily_rows), default=1),
    }


def keep_index_fresh(app, log_path, every_seconds: int = 60):
    """Build the index at start-up and keep it current in the background, so
    even the first visit to Analytics after a restart is quick."""
    def run():
        from .db import close_db, get_db

        index = _index_for(log_path)
        while True:
            try:
                with app.app_context():
                    hostnames = all_site_hostnames(get_db())
                    close_db()
                index.refresh(hostnames)
            except Exception:  # never let the reader stop over one bad file
                app.logger.exception("Could not read the traffic logs")
            time.sleep(every_seconds)

    thread = threading.Thread(target=run, name="webmanager-traffic-index", daemon=True)
    thread.start()
    return thread
