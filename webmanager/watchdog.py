"""Keeps an eye on the hosting once a minute so nobody has to.

- If the web server in front of the sites has died, start it again.
- Ask every running site for its home page; after two misses in a row call it
  down (and try to bring an app's container back), and say so when it recovers.
- Keep a per-day tally of those checks: the "uptime" figure on each site's page.
- Send a notification (see notifications.py) for those events, for source and
  WebManager updates that failed or are waiting, and for a nearly full disk.

What has already been announced is remembered in a small file in the data
folder, so a restart doesn't repeat old news.
"""

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

from . import activity, cleanup, failover, health, update_status
from .db import get_db
from .domains import site_hostnames
from .redact import scrub

INTERVAL_SECONDS = 60
FAILURES_BEFORE_DOWN = 2
UPTIME_KEEP_DAYS = 90
# Apps that failed to start are tried again, first after this long, then
# twice as long each time (up to the maximum) while they keep failing.
APP_RETRY_FIRST_SECONDS = 120
APP_RETRY_MAX_SECONDS = 3600
DISK_WARN_PERCENT = 10
DISK_REMIND_SECONDS = 24 * 3600
MANY_SITES_LISTED = 20
FAILOVER_CHECKLIST = (
    ("1. Keep the old primary off", "If it comes back it also takes changes. Leave it off, or join it to this "
                                    "server as a replica."),
    ("2. Check DNS points here", "The dashboard and site addresses (or the tunnel) must reach this server now."),
    ("3. Check apps started", "Apps were stopped on the replica; make sure each one is running."),
    ("4. Recent changes may be missing", "Anything saved on the old primary after the last sync isn't here."),
)


def _iso(moment) -> str | None:
    if not moment:
        return None
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(float(moment)))


def duration(seconds) -> str:
    """A human length of time: "45 seconds", "12 minutes", "3 hours 5 minutes", "2 days 4 hours"."""
    seconds = max(0, int(seconds or 0))
    if seconds < 60:
        return f"{seconds} second{'' if seconds == 1 else 's'}"
    parts = []
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        amount, seconds = divmod(seconds, size)
        if amount:
            parts.append(f"{amount} {unit}{'' if amount == 1 else 's'}")
        if len(parts) == 2:
            break
    return " ".join(parts)


def _git(folder, *arguments) -> str:
    try:
        result = subprocess.run(["git", "-C", str(folder), *arguments], capture_output=True, text=True,
                                timeout=10, check=False, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.5):
            return True
    except OSError:
        return False


class Watchdog:
    def __init__(self, app):
        self.app = app
        self._stop = threading.Event()
        self._thread = None
        # site id -> {"fails": n, "down": bool, "name": str, "down_since": unix time or None}
        self._sites: dict[int, dict] = {}
        self._app_retries: dict[int, dict] = {}  # app id -> {"delay": s, "next": epoch}
        self._state_path = Path(
            app.config.get("WATCHDOG_STATE_FILE") or Path(app.instance_path) / "watchdog-state.json"
        )
        self._state = self._load_state()
        self._primed = False
        self.last_run = None
        self._lock = threading.Lock()

    # -- lifecycle ---------------------------------------------------------
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="webmanager-watchdog", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def check_failover_now(self):
        """Announce a failover at once (just promoted, or just started after
        webmanager-promote) instead of at the next round, which a quick
        follow-up event could otherwise overtake."""
        with self._lock:
            try:
                self._watch_failover()
                self._save_state()
            except Exception:  # noqa: BLE001
                self.app.logger.exception("Failover check failed")

    def _run(self):
        self.check_failover_now()
        if self._stop.wait(45):  # let the sites finish starting first
            return
        while True:
            try:
                self.run_once()
            except Exception:  # noqa: BLE001 - the watchdog must outlive its own bugs
                self.app.logger.exception("Watchdog round failed")
            if self._stop.wait(INTERVAL_SECONDS):
                return

    # -- remembered announcements ---------------------------------------------
    def _load_state(self) -> dict:
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_state(self):
        try:
            temporary = self._state_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(self._state), encoding="utf-8")
            temporary.replace(self._state_path)
        except OSError:
            pass

    def _notify(self, event, title, text, level="info", details=None, link=None, owners=(), admin=True):
        """To the server's webhook (unless ``admin`` is False) and the own
        webhooks of ``owners`` (the people the message is about)."""
        notifier = self.app.extensions.get("notifier")
        if notifier is None:
            return
        if owners or not admin:
            notifier.send(event, title, text, level, details=details, link=link, owners=owners, admin=admin)
        else:
            notifier.send(event, title, text, level, details=details, link=link)

    def _link(self, path):
        notifier = self.app.extensions.get("notifier")
        return notifier.link(path) if notifier is not None else None

    @property
    def _is_replica(self) -> bool:
        manager = self.app.extensions.get("replication_manager")
        return bool(manager is not None and manager.is_replica)

    def site_states(self) -> dict[int, dict]:
        """A copy of what the watchdog knows about each running site it
        watches: {"down", "down_since", "fails", "name"}. Read-only."""
        # list(items()) and dict.copy() are single steps under the GIL, so this
        # is safe while a round is changing the states.
        return {site_id: state.copy() for site_id, state in list(self._sites.items())}

    # -- one round -------------------------------------------------------------
    def run_once(self):
        with self._lock:
            self._run_once()

    def _run_once(self):
        with self.app.app_context():
            database = get_db()
            runtime = self.app.extensions["runtime_manager"]
            if runtime.nginx_binary:
                self._watch_sites(database, runtime)
            if not self._is_replica:
                self._retry_failed_apps(database, runtime)
                self._watch_sources(database)
                self._prune_unverified_domains(database)
                self._release_replica_names(database)
            self._watch_program_update()
            self._tidy_disk()
            self._watch_disk()
            self._watch_failover()
        self._primed = True
        self._save_state()
        self.last_run = time.time()

    def _prune_unverified_domains(self, database):
        """Own domains nobody verified within a week are removed (primary
        only: a replica never writes its database)."""
        from . import own_domains

        if self._is_replica:
            return
        try:
            removed = own_domains.prune_unverified(database)
            if removed:
                database.commit()
                activity.record_system(self.app, "Removed unverified domains",
                                       "Not verified within 7 days: " + ", ".join(removed), ok=True)
        except Exception:  # noqa: BLE001 - never stop the watchdog round
            self.app.logger.exception("Could not remove unverified domains")

    def _release_replica_names(self, database):
        """Release replica numbers whose address isn't a replica any more
        (this server, a server that now reports as primary, or one silent for
        server_aliases.STALE_DAYS days), then stop passing their names on and
        remove the Cloudflare routes WebManager made for them."""
        from . import cloudflare, server_aliases

        if self._is_replica:
            return
        hub = self.app.extensions.get("mesh_hub")
        try:
            released = server_aliases.prune(database, hub.roles() if hub is not None else {})
        except Exception:  # noqa: BLE001 - never stop the watchdog round
            self.app.logger.exception("Could not release replica names")
            return
        if not released:
            return
        domain = server_aliases.base_domain(database) or "<dashboard domain>"
        for number, url, reason in released:
            if hub is not None:
                hub._named.discard(url)
            activity.record_system(self.app, "Released a replica name",
                                   f"{server_aliases.PREFIX}{number}.{domain} ({url}): {reason}.", ok=True)
        runtime = self.app.extensions.get("runtime_manager")
        if runtime is not None and runtime.nginx_binary:
            try:
                runtime.apply_nginx_configs()
            except Exception:  # noqa: BLE001
                self.app.logger.exception("Web server not refreshed after releasing replica names")
        cloudflare.request_sync(self.app)

    def _retry_failed_apps(self, database, runtime):
        """Start apps that failed to start again, with a growing delay, so a
        passing cause (no network during a build, a race while many apps start
        at once) doesn't leave an app down until someone starts it by hand."""
        if not self.app.config.get("APPS_ENABLED"):
            self._app_retries.clear()
            return
        rows = database.execute(
            "SELECT id, name, status FROM sites WHERE kind = 'app' AND status IN ('error', 'starting')"
        ).fetchall()
        failed = {row["id"]: row["name"] for row in rows if row["status"] == "error"}
        retrying = {row["id"] for row in rows}
        for site_id in list(self._app_retries):
            # Keep the delay while a retry is starting, so a failing app backs
            # off; forget it once it runs, is stopped or is deleted.
            if site_id not in retrying:
                del self._app_retries[site_id]
        now = time.time()
        for site_id, name in failed.items():
            retry = self._app_retries.get(site_id)
            if retry is None:
                self._app_retries[site_id] = {"delay": APP_RETRY_FIRST_SECONDS, "next": now + APP_RETRY_FIRST_SECONDS}
                continue
            if now < retry["next"]:
                continue
            if runtime.start_app_async(site_id):
                self.app.logger.warning("App %s (%s) failed to start earlier; trying again", site_id, name)
                delay = min(retry["delay"] * 2, APP_RETRY_MAX_SECONDS)
                self._app_retries[site_id] = {"delay": delay, "next": now + delay}

    def _watch_sites(self, database, runtime):
        gateway_port = self.app.config["SITE_GATEWAY_PORT"]
        rows = database.execute("SELECT * FROM sites WHERE status = 'running'").fetchall()
        sites = [(row, site_hostnames(database, row)) for row in rows]
        sites = [(row, names) for row, names in sites if names]
        if not sites:
            self._sites.clear()
            return
        if not _port_open(gateway_port):
            # The managed Nginx is gone (killed, crashed, out of memory).
            self.app.logger.warning("Site web server is not answering; starting it again.")
            runtime.restore_sites(include_apps=not self._is_replica)
            runtime.restore_gateway()
            time.sleep(1.5)
            back = _port_open(gateway_port)
            activity.record_system(
                self.app, "Restarted the site web server",
                "It had stopped answering." + ("" if back else " It is still down."), ok=back,
            )
            details = [("Came back", "yes" if back else "no"), ("Port", str(gateway_port)),
                       ("What to do", "Nothing, it is serving again; if it happens often check memory and disk "
                                      "on the System page." if back else
                                      "Sites are unreachable. Read the Nginx check below, fix the config it "
                                      "names (or free memory/disk), then restart WebManager.")]
            if not back:
                details.append(("Nginx check", self._nginx_check(runtime)))
            self._notify(
                "gateway_restarted" if back else "gateway_down",
                "Site web server restarted" if back else "Site web server is down",
                "The web server in front of your sites had stopped answering. "
                + ("WebManager started it again." if back else "Starting it again did not work."),
                "warning" if back else "error",
                details=details,
            )
            if not back:
                return
        day = time.strftime("%Y-%m-%d", time.gmtime())
        tallies = []
        seen = set()
        went_down = []
        for row, names in sites:
            seen.add(row["id"])
            code = health.probe_site(gateway_port, names[0])
            answered = code is not None and code < 500
            tallies.append((row["id"], day, 0 if answered else 1))
            state = self._sites.setdefault(row["id"], {"fails": 0, "down": False})
            state["name"] = row["name"]
            if answered:
                if state["down"]:
                    activity.record_system(self.app, "Site is answering again", row["name"])
                    since = state.get("down_since")
                    self._notify(
                        "site_back", f"{row['name']} is back", f"{names[0]} is answering again.", "ok",
                        details=[("Site", row["name"]), ("Address", names[0]),
                                 ("Down for", duration(time.time() - since) if since else None)],
                        link=self._link(f"/sites/{row['id']}"), owners=[row["user_id"]],
                    )
                state.update(fails=0, down=False, down_since=None)
                continue
            state["fails"] += 1
            if state["fails"] >= FAILURES_BEFORE_DOWN and not state["down"]:
                state["down"] = True
                state["down_since"] = time.time()
                problem = "no answer" if code is None else f"HTTP {code}"
                activity.record_system(self.app, "Site stopped answering", f"{row['name']} ({problem})", ok=False)
                restarted = False
                if row["kind"] == "app" and not self._is_replica:
                    # Starts the container again if it is gone; a no-op if it runs.
                    restarted = bool(runtime.start_app_async(row["id"]))
                went_down.append((row, names, problem, dict(state), restarted))
        if len(went_down) == 1:
            row, names, problem, state, restarted = went_down[0]
            self._notify_site_down(database, runtime, went_down[0], owners=[row["user_id"]])
        elif went_down:
            self._notify_many_down(went_down, admin=True)
            # Each owner hears about their own sites, on their own webhook.
            by_owner = {}
            for entry in went_down:
                by_owner.setdefault(entry[0]["user_id"], []).append(entry)
            for owner, entries in by_owner.items():
                if len(entries) == 1:
                    self._notify_site_down(database, runtime, entries[0], owners=[owner], admin=False)
                else:
                    self._notify_many_down(entries, owners=[owner], admin=False)
        for site_id in list(self._sites):
            if site_id not in seen:
                del self._sites[site_id]
        if not self._is_replica:
            database.executemany(
                """
                INSERT INTO site_uptime (site_id, day, checks, failures) VALUES (?, ?, 1, ?)
                ON CONFLICT(site_id, day) DO UPDATE
                SET checks = checks + 1, failures = failures + excluded.failures
                """,
                tallies,
            )
            database.execute(
                "DELETE FROM site_uptime WHERE day < date('now', ?)", (f"-{UPTIME_KEEP_DAYS} days",)
            )
            database.commit()

    def _notify_site_down(self, database, runtime, entry, owners=(), admin=True):
        row, names, problem, state, restarted = entry
        self._notify(
            "site_down", f"{row['name']} is down", f"{names[0]} is not answering ({problem}).", "error",
            details=self._site_down_details(database, runtime, row, names, problem, state, restarted),
            link=self._link(f"/sites/{row['id']}"), owners=owners, admin=admin,
        )

    def _notify_many_down(self, entries, owners=(), admin=True):
        listed = [f"{row['name']} ({names[0]}): {problem}" for row, names, problem, _state, _r in entries]
        more = len(listed) - MANY_SITES_LISTED
        text = "\n".join(listed[:MANY_SITES_LISTED]) + (f"\nand {more} more" if more > 0 else "")
        self._notify(
            "site_down_many", f"{len(entries)} sites are down",
            f"These stopped answering in the same check:\n{text}", "error",
            details=[("Sites down", str(len(entries))), ("Since", _iso(time.time())),
                     ("What to do", "Many sites failing at once usually means the server, its network or the "
                                    "web server in front is the problem, not each app. Check the System page "
                                    "first (disk, memory, Nginx), then the sites one by one.")],
            link=self._link("/?view=sites"), owners=owners, admin=admin,
        )

    def _nginx_check(self, runtime) -> str:
        """The first line of `nginx -t`'s complaint, or that it passed."""
        try:
            runtime._run_nginx(("-t",))
        except Exception as exc:  # noqa: BLE001 - RuntimeErrorDetail and anything else
            return (str(exc).strip().splitlines() or ["nginx -t failed"])[0]
        return "nginx -t passed"

    def _site_down_details(self, database, runtime, row, names, problem, state, restarted) -> list:
        details = [
            ("Site", row["name"]), ("Address", names[0]), ("Kind", "app" if row["kind"] == "app" else "website"),
            ("Problem", problem), ("Down since", _iso(state.get("down_since"))),
            ("Failed checks", str(state.get("fails"))),
        ]
        if row["kind"] == "app":
            info = None
            container_runtime = getattr(runtime, "container_runtime", None)
            if container_runtime is not None:
                try:
                    info = container_runtime.inspect(container_runtime.container_name(row["id"]), timeout=10)
                except Exception:  # noqa: BLE001 - the message still goes out
                    info = None
            container = (info or {}).get("State") or {}
            memory = ((info or {}).get("HostConfig") or {}).get("Memory")
            memory_mb = round(memory / 1048576) if memory else row["app_memory_mb"]
            details += [
                ("Container", container.get("Status") or ("not found" if container_runtime else None)),
                ("Exit code", str(container["ExitCode"]) if container.get("ExitCode") is not None else None),
                ("Out of memory", ("yes" if container.get("OOMKilled") else "no") if container else None),
                ("Restarts", str(info["RestartCount"]) if info and info.get("RestartCount") is not None else None),
                ("Memory limit", f"{memory_mb} MB" if memory_mb else None),
                ("Restart started", "yes" if restarted else "no"),
            ]
        details.append(("Last error", scrub(row["last_error"], 500)))
        commit = database.execute(
            "SELECT current_commit FROM repositories WHERE id = ?", (row["repository_id"],)
        ).fetchone() if row["repository_id"] else None
        details.append(("Deployed commit", (commit["current_commit"] or "")[:12] if commit else None))
        details.append(("What to do", self._site_down_advice(row, details, restarted)))
        return details

    @staticmethod
    def _site_down_advice(row, details, restarted) -> str:
        facts = {label: value for label, value in details}
        if row["kind"] != "app":
            return ("Open the site on the dashboard and check that its folder still has the files and that "
                    "the address (DNS or tunnel) still points here. Restart it from its page if it looks fine.")
        if facts.get("Out of memory") == "yes":
            return "The app ran out of memory: raise its memory limit on its Resources tab, then restart it."
        if facts.get("Container") == "not found":
            return "The app's container is gone: open the site and press Deploy to build and start it again."
        if restarted or facts.get("Restart started") == "yes":
            return ("WebManager already started a restart. If the site is still down in a few minutes, open its "
                    "Logs tab to see why the app exits, fix that, and deploy again.")
        return "Open the site's Logs tab to see why the app stopped, then restart or redeploy it."


    def _watch_sources(self, database):
        current = {}
        for row in database.execute(
            "SELECT id, user_id, name, url, branch, local_path, update_state, update_error, pending_commit "
            "FROM repositories"
        ).fetchall():
            if row["update_state"] == "failed":
                current[f"{row['id']}:failed:{row['update_error']}"] = row
            elif row["pending_commit"]:
                current[f"{row['id']}:pending:{row['pending_commit']}"] = row
        known = set(self._state.get("sources", []))
        if self._primed or "sources" in self._state:
            for key, row in current.items():
                if key not in known:
                    self._notify_source(database, row, failed=":failed:" in key)
        self._state["sources"] = sorted(current)

    def _notify_source(self, database, row, failed: bool):
        sites = ", ".join(
            site["name"] for site in database.execute(
                "SELECT name FROM sites WHERE repository_id = ? ORDER BY name COLLATE NOCASE", (row["id"],)
            ).fetchall()
        ) or "none"
        link = self._link("/?view=sources")
        hide = (row["url"], row["local_path"])
        if failed:
            self._notify(
                "source_update_failed", f"Update check failed for {row['name']}",
                scrub(row["update_error"] or "No details were recorded.", 500, hide=hide), "error",
                details=[("Source", row["name"]), ("Branch", row["branch"] or "default"),
                         ("Commit tried", (row["pending_commit"] or "")[:12] or "the newest"),
                         ("Error", scrub(row["update_error"], 500, hide=hide)), ("Sites using it", sites),
                         ("What to do", "Open the source: fix the problem the error names (a failing check, a "
                                        "bad branch or a lost Git login) and press Check for updates. The "
                                        "running sites keep their old version meanwhile.")],
                link=link, owners=[row["user_id"]],
            )
            return
        commit = row["pending_commit"]
        subject = author = ""
        local = Path(row["local_path"] or "")
        for folder in (local.parent / f".{local.name}.pending", local):
            if row["local_path"] and folder.is_dir():
                found = _git(folder, "log", "-1", "--format=%s%x1f%an", commit)
                if found:
                    subject, _, author = found.partition("\x1f")
                    break
        self._notify(
            "source_update_waiting", f"An update for {row['name']} is waiting",
            f"Revision {commit[:12]} passed its checks and waits for approval.", "info",
            details=[("Source", row["name"]), ("Commit", commit[:12]), ("Subject", scrub(subject, 300)),
                     ("Author", scrub(author, 100)), ("Sites using it", sites),
                     ("What to do", "Open the source and approve the update to deploy it, or leave it to "
                                    "keep the current version.")],
            link=link, owners=[row["user_id"]],
        )

    def _watch_program_update(self):
        from . import version

        status = update_status.read_update_status()
        state = status.get("state")
        installed = status.get("installed_commit")
        key = f"{state}:{status.get('available_commit')}" if state == "error" else ""
        if key and key != self._state.get("update_error"):
            if "update_error" in self._state:
                self._notify(
                    "program_update_failed", "WebManager update failed",
                    scrub(status.get("message") or "The update didn't install.", 500), "error",
                    details=[("From", (installed or "")[:12] or None),
                             ("To", (status.get("available_commit") or "")[:12] or None),
                             ("State", state), ("Detail", scrub(status.get("detail"), 500)),
                             ("Message", scrub(status.get("message"), 500)),
                             ("What to do", "WebManager keeps running its old version. Open System → Updates, "
                                            "read the detail, and press Install again once it is fixed.")],
                    link=self._link("/admin/?section=updates"),
                )
        self._state["update_error"] = key
        previous = self._state.get("installed")
        if installed and previous and installed != previous:
            activity.record_system(self.app, "WebManager was updated", f"Now running {installed[:12]}.")
            subjects = _git(update_status.APP_DIR, "log", "--no-merges", "--format=%s", "-n", "5", f"{previous}..{installed}")
            self._notify(
                "program_updated", "WebManager was updated", f"Now running {installed[:12]}.", "ok",
                details=[("Old commit", previous[:12]), ("New commit", installed[:12]),
                         ("Old version", self._state.get("version")), ("New version", version.VERSION),
                         ("Changes", scrub(subjects, 900) if subjects else None)],
                link=self._link("/admin/?section=updates"),
            )
        if installed:
            self._state["installed"] = installed
        self._state["version"] = version.VERSION

    def _watch_failover(self):
        """Tell people when the group fails over (same as the page warning)."""
        situation = failover.state(self.app)
        current = f"{situation['kind']}:{situation['key']}" if situation else ""
        previous = self._state.get("failover", "")
        self._state["failover"] = current
        if current == previous or not current and not previous:
            return
        host = socket.gethostname()
        link = self._link("/admin/?section=updates")
        now = _iso(time.time())
        if not situation:
            if previous.startswith("primary_down:"):
                self._notify("primary_back", "The primary is answering again", f"{host} is syncing from it again.",
                             "ok", details=[("This server", host), ("Time", now)], link=link)
            return
        if situation["kind"] == "promoted":
            self._notify(
                "failover_promoted", f"Failed over: {host} is now the primary",
                f"It took over from {situation.get('from') or 'the previous primary'}.", "error",
                details=[("This server", host), ("Took over from", situation.get("from")),
                         ("Promoted at", situation.get("at") or now), ("By", situation.get("by")),
                         ("Last database sync", situation.get("config_synced_at")),
                         ("Last data sync", situation.get("data_synced_at")), *FAILOVER_CHECKLIST],
                link=link,
            )
        elif situation["kind"] == "primary_down":
            self._notify(
                "primary_down", "The primary server isn't answering",
                f"{host} can't reach the primary. It keeps serving sites, but changes can't be saved.", "error",
                details=[("This server", host), ("Primary", situation.get("primary")),
                         ("Last sync", situation.get("since")), ("Time", now),
                         ("Error", scrub(situation.get("error"), 500)),
                         ("What to do", "If the primary is gone for good, promote this server "
                                        "(System → Servers, or sudo webmanager-promote).")],
                link=link,
            )
        else:
            self._notify(
                "two_primaries", "Two servers are acting as the primary",
                f"{host} and {situation['other_name']} both accept changes.", "error",
                details=[("This server", host), ("Other primary", f"{situation['other_name']} ({situation['other']})"),
                         ("Newer", host if situation.get("this_is_newer") else situation["other_name"]),
                         ("Time", now),
                         ("What to do", "Join the older one to the newer one as a replica."), *FAILOVER_CHECKLIST],
                link=link,
            )

    def _tidy_disk(self):
        """Clear leftovers once a day, and right away when free space drops
        under cleanup.LOW_FREE_PERCENT (at most every 10 minutes then)."""
        now = time.time()
        low = cleanup.free_percent(self.app.instance_path) < cleanup.LOW_FREE_PERCENT
        last = float(self._state.get("cleanup_at", 0))
        if now - last < (600 if low else cleanup.ROUTINE_SECONDS):
            return
        self._state["cleanup_at"] = now
        runtime = self.app.extensions.get("runtime_manager")
        container = getattr(runtime, "container_runtime", None)
        try:
            result = cleanup.run(getattr(container, "binary", None), self.app.config.get("LOG_ROOT"),
                                 self.app.instance_path, aggressive=low, runtime=container)
        except Exception:  # noqa: BLE001 - never stop the watchdog round
            self.app.logger.exception("Automatic cleanup failed")
            return
        if result["done"]:
            activity.record_system(self.app, "Cleaned up disk space" + (" (disk was low)" if low else ""),
                                   cleanup.summary(result), ok=True)

    def _watch_disk(self):
        path = self.app.instance_path
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            return
        free_percent = 100 * usage.free / usage.total if usage.total else 100
        now = time.time()
        if free_percent >= DISK_WARN_PERCENT:
            self._state.pop("disk_warned_at", None)
            return
        if now - float(self._state.get("disk_warned_at", 0)) < DISK_REMIND_SECONDS:
            return
        self._state["disk_warned_at"] = now
        from .backups import backup_dir
        from .system_metrics import directory_size

        folders = []
        for label, folder in (("Sources", self.app.config.get("REPOSITORY_ROOT")),
                              ("Logs", self.app.config.get("LOG_ROOT")), ("Backups", backup_dir(self.app))):
            size = directory_size(folder) if folder else None
            if size is not None:
                folders.append((label, size))
        folders.sort(key=lambda item: item[1], reverse=True)
        self._notify(
            "disk_low", "Disk is almost full",
            "Updates, backups and deploys will start failing.", "warning",
            details=[("Where", "WebManager's data folder"), ("Free", f"{usage.free // (1024 * 1024)} MB"),
                     ("Free %", f"{free_percent:.0f}%"),
                     ("What to do", "Free space now: delete old backups and unused sites, and prune old "
                                    "Docker images/build cache (System → Updates shows the biggest folders)."),
                     *[(f"{label} use", f"{size // (1024 * 1024)} MB") for label, size in folders[:3]]],
            link=self._link("/admin/?section=updates"),
        )


def uptime_summary(database, site_id: int, days: int = 30):
    """{"percent", "checks", "failures", "days"} for a site, or None before the
    first check."""
    row = database.execute(
        """
        SELECT COALESCE(SUM(checks), 0) AS checks, COALESCE(SUM(failures), 0) AS failures,
               COUNT(*) AS days
        FROM site_uptime WHERE site_id = ? AND day >= date('now', ?)
        """,
        (site_id, f"-{days} days"),
    ).fetchone()
    if not row["checks"]:
        return None
    return {
        "percent": round(100 * (row["checks"] - row["failures"]) / row["checks"], 2),
        "checks": row["checks"],
        "failures": row["failures"],
        "days": row["days"],
    }
