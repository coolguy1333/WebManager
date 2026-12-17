#!/usr/bin/env python3
"""A safe, made-up WebManager to look at while developing.

    python scripts/demo.py            # http://127.0.0.1:5055/demo/
    python scripts/demo.py --port 0   # any free port (printed)

It starts the real app (create_app) on 127.0.0.1 with a temporary data
folder, fills it with made-up people, sites, apps, domains, feedback,
activity and backups, and adds a /demo/ page with a sign-in link for each
made-up person. Those /demo/ routes exist only in this script.

It is for development only:

- It refuses to start anywhere that looks like a real WebManager (see
  production_signs()).
- It never talks to anything outside this machine: every connection that
  isn't to 127.0.0.1 is refused, no program is started except local,
  read-only Git, and no email is sent (see the "Nothing leaves this
  machine" section). Nginx, Docker/Podman, Cloudflare, GitHub and Google are
  stood in for or turned off.
- Everything it writes goes in a temporary folder that is deleted on exit.
"""

from __future__ import annotations

import argparse
import errno
import ipaddress
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parent.parent
HOST = "127.0.0.1"
DEFAULT_PORT = 5055
# Reserved for documentation (RFC 5737 / RFC 2606): no real machine or site.
PEER_A = "http://198.51.100.21:8080"
PEER_B = "http://198.51.100.22:8080"
BASE_DOMAIN = "sites.demo.invalid"


# ---------------------------------------------------------------------------
# Never on a real server
# ---------------------------------------------------------------------------
def production_signs(environ=None, exists=os.path.exists) -> list[str]:
    """Why this machine looks like a real WebManager (empty: safe to run)."""
    env = os.environ if environ is None else environ
    signs = []
    settings_file = env.get("WEBMANAGER_SETTINGS_FILE") or "/etc/webmanager/webmanager.env"
    for path in dict.fromkeys(("/etc/webmanager", settings_file, "/var/lib/webmanager", "/var/lib/webmanager-updater")):
        if exists(path):
            signs.append(f"{path} exists (a WebManager is installed here)")
    if env.get("WEBMANAGER_SESSION_COOKIE_SECURE", "").strip().lower() in {"1", "true", "yes", "on"}:
        signs.append("WEBMANAGER_SESSION_COOKIE_SECURE is on")
    for name in ("WEBMANAGER_GOOGLE_CLIENT_ID", "WEBMANAGER_GOOGLE_CLIENT_SECRET"):
        if env.get(name, "").strip():
            signs.append(f"{name} is set (real Google credentials)")
    for name, value in env.items():
        upper = name.upper()
        if value.strip() and ("CLOUDFLARE" in upper or upper.startswith("CF_")) and (
                "TOKEN" in upper or "KEY" in upper):
            signs.append(f"{name} is set (a Cloudflare token)")
    for name in ("WEBMANAGER_GOOGLE_REDIRECT_URI", "WEBMANAGER_PUBLIC_URL"):
        if env.get(name, "").strip().lower().startswith("https://"):
            signs.append(f"{name} is an https address")
    if env.get("WEBMANAGER_SITE_PUBLIC_SCHEME", "").strip().lower() == "https":
        signs.append("WEBMANAGER_SITE_PUBLIC_SCHEME is https")
    for name in ("WEBMANAGER_DATA_DIR", "WEBMANAGER_REPLICA_OF", "WEBMANAGER_PEERS", "WEBMANAGER_PEER_TOKEN",
                 "WEBMANAGER_STATUS_TOKEN"):
        if env.get(name, "").strip():
            signs.append(f"{name} is set (this shell is set up for a real WebManager)")
    return signs


# ---------------------------------------------------------------------------
# Nothing leaves this machine
# ---------------------------------------------------------------------------
class DemoBlocked(ConnectionRefusedError):
    """Something tried to reach outside the demo."""


def _is_local(host) -> bool:
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:
        return False


def block_network():
    """Refuse every connection, datagram and name lookup that isn't for this
    machine. Covers requests, urllib, smtplib and the DNS code alike."""
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex
    real_sendto, real_getaddrinfo = socket.socket.sendto, socket.getaddrinfo

    def check(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple) \
                and not _is_local(address[0]):
            raise DemoBlocked(errno.ECONNREFUSED, f"The demo never connects to {address[0]}.")

    def connect(self, address):
        check(self, address)
        return real_connect(self, address)

    def connect_ex(self, address):
        check(self, address)
        return real_connect_ex(self, address)

    def sendto(self, *args):
        check(self, args[-1])
        return real_sendto(self, *args)

    def getaddrinfo(host, *args, **kwargs):
        if host is not None and not _is_local(host.decode() if isinstance(host, bytes) else host):
            raise socket.gaierror(socket.EAI_NONAME, f"The demo never looks up {host}.")
        return real_getaddrinfo(host, *args, **kwargs)

    socket.socket.connect, socket.socket.connect_ex = connect, connect_ex
    socket.socket.sendto, socket.getaddrinfo = sendto, getaddrinfo


# Git subcommands that only read or write the local checkout.
LOCAL_GIT = {"init", "add", "commit", "rev-parse", "log", "show", "status", "diff", "branch", "symbolic-ref",
             "config", "ls-files", "cat-file", "for-each-ref", "describe", "checkout", "reset", "rev-list",
             "ls-tree", "show-ref", "version", "--version"}


def _git_subcommand(arguments) -> str:
    skip = False
    for argument in arguments[1:]:
        if skip:
            skip = False
        elif argument in ("-C", "-c", "--git-dir", "--work-tree"):
            skip = True
        elif not argument.startswith("-") or argument == "--version":
            return argument
    return ""


def block_programs():
    """Refuse to start any program except local Git: no Nginx, no Docker or
    Podman, no systemctl, sudo or ssh."""
    real_popen = subprocess.Popen

    class Popen(real_popen):
        def __init__(self, args, *rest, **kwargs):
            command = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args)
            program = os.path.basename(os.fsdecode(command[0])) if command else ""
            words = [os.fsdecode(word) for word in command]
            if kwargs.get("shell") or program != "git" or _git_subcommand(words) not in LOCAL_GIT:
                raise FileNotFoundError(errno.ENOENT, f"The demo doesn't run {' '.join(words[:2])!r}")
            super().__init__(args, *rest, **kwargs)

    subprocess.Popen = Popen


# ---------------------------------------------------------------------------
# Stand-ins for Nginx and the container runtime
# ---------------------------------------------------------------------------
CONTAINERS: dict[str, dict] = {}  # container name -> {"status", "restarts", "image", "started", "memory_mb", "cpus"}

APP_LOG = """\
2026-12-13T09:00:01.118204Z > demo-app@1.4.2 start
2026-12-13T09:00:01.118611Z > node server.js
2026-12-13T09:00:01.402719Z Listening on 0.0.0.0:8080
2026-12-13T09:00:07.050121Z GET /health 200 2ms
2026-12-13T09:04:11.730018Z GET /api/checks?limit=50&cursor=eyJpZCI6MTIzNDU2Nzg5MCwidHMiOiIyMDI2LTEyLTEzVDA5OjA0OjExWiJ9&include=history,incidents,maintenance-windows 200 18ms
2026-12-13T09:10:44.001522Z warn: check "payments-eu-west" took 4211ms (slow threshold 2000ms)
2026-12-13T09:12:03.559190Z GET /health 200 1ms"""


def install_stand_ins():
    from webmanager import apps as app_support
    from webmanager.db import get_db
    from webmanager.services import RuntimeManager

    def answer(stdout="", returncode=0):
        return subprocess.CompletedProcess([], returncode, stdout, "")

    class DemoContainers(app_support.ContainerRuntime):
        """Answers like docker would, from CONTAINERS. Starts nothing."""

        def _run(self, arguments, timeout=60, check=True):
            verb = arguments[0]
            name = arguments[-1]
            if verb == "info":
                return answer("27.3.1\n")
            if verb == "inspect":
                box = CONTAINERS.get(name)
                if box is None:
                    return answer(returncode=1)
                return answer(json.dumps([{
                    "State": {"Status": box["status"], "StartedAt": box["started"]},
                    "RestartCount": box["restarts"],
                    "Config": {"Image": box["image"], "Env": ["PORT=8080"], "Labels": {}},
                    "HostConfig": {"Memory": box["memory_mb"] * 1048576, "NanoCpus": int(box["cpus"] * 1e9),
                                   "PidsLimit": 256},
                }]))
            if verb == "logs":
                return answer(APP_LOG if name in CONTAINERS else "")
            if verb == "ps":
                return answer("\n".join(n for n, box in CONTAINERS.items() if box["status"] == "running"))
            if verb == "stats":
                lines = []
                for wanted in arguments[4:]:
                    box = CONTAINERS.get(wanted)
                    if box and box["status"] == "running":
                        used = round(box["memory_mb"] * box["load"])
                        lines.append(f"{wanted}\t{box['load'] * 61:.2f}%\t{used}MiB / {box['memory_mb']}MiB\t"
                                     f"{box['load'] * 100:.2f}%\t1.2MB / 3.4MB\t0B / 12.3MB\t14")
                return answer("\n".join(lines))
            return answer()

    def start_app(self, site_id, force=False, rebuild=False):
        add_container(site_id)
        self._set_site_state(get_db(), site_id, "running", "container", None, None)

    def stop_app(self, site):
        box = CONTAINERS.get(app_support.ContainerRuntime.container_name(site["id"]))
        if box:
            box["status"] = "exited"
        self._set_site_state(get_db(), site["id"], "stopped", "container", None, None)

    RuntimeManager.container_runtime = property(
        lambda self: DemoContainers("docker", Path(self.app.instance_path) / "app-work", self.app.logger)
        if self.app.config.get("APPS_ENABLED") else None)
    RuntimeManager.nginx_binary = property(lambda self: "nginx")
    RuntimeManager._run_nginx = lambda self, arguments: answer()
    RuntimeManager._wait_for_nginx = lambda self, pid_file: True
    RuntimeManager._start_app = start_app
    RuntimeManager._stop_app = stop_app


def add_container(site_id, status="running", restarts=0, memory_mb=256, cpus=0.5, load=0.42):
    CONTAINERS[f"webmanager-app-{site_id}"] = {
        "status": status, "restarts": restarts, "image": f"webmanager-app-{site_id}:3f9c2ab71d04",
        "started": (datetime.now(timezone.utc) - timedelta(hours=7)).strftime("%Y-%m-%dT%H:%M:%S.000000000Z"),
        "memory_mb": memory_mb, "cpus": cpus, "load": load,
    }


OUTBOX: list[dict] = []  # emails the demo would have sent

GITHUB_REPOSITORIES = [
    {"full_name": "riley-demo/portfolio", "url": "https://github.com/riley-demo/portfolio.git", "private": False,
     "branch": "main", "description": "My portfolio site", "pushed_at": "2026-12-11T18:22:05Z",
     "installation_id": None},
    {"full_name": "riley-demo/uptime-monitor", "url": "https://github.com/riley-demo/uptime-monitor.git",
     "private": True, "branch": "main", "description": "Checks that my sites answer and keeps a history",
     "pushed_at": "2026-12-09T07:41:50Z", "installation_id": None},
    {"full_name": "riley-demo/a-repository-with-a-really-long-name-for-layout-testing-purposes",
     "url": "https://github.com/riley-demo/a-repository-with-a-really-long-name-for-layout-testing-purposes.git",
     "private": False, "branch": "release/2026-winter-refresh",
     "description": "A description long enough to wrap onto several lines on a phone, to see how the list copes "
                    "with it and whether the buttons stay where they should.",
     "pushed_at": "2026-10-02T12:00:00Z", "installation_id": None},
    {"full_name": "riley-demo/notes", "url": "https://github.com/riley-demo/notes.git", "private": True,
     "branch": "main", "description": "", "pushed_at": "2025-03-14T09:26:53Z", "installation_id": None},
]


def install_service_stand_ins():
    """Email is collected, not sent; GitHub answers come from a made-up list;
    update checks don't run."""
    from webmanager import github, mailer, update_status

    def send(database, to, subject, body):
        OUTBOX.append({"to": to, "subject": subject, "body": body})
        del OUTBOX[:-50]

    mailer.send = send
    github.cached_repositories = lambda user_id, token, refresh=False, database=None, kind="oauth": list(
        GITHUB_REPOSITORIES)
    github.user_token = lambda database, user_id: "demo-not-a-token"
    update_status.run_live_check = lambda app, wait=False, timeout=20: None


# ---------------------------------------------------------------------------
# The app
# ---------------------------------------------------------------------------
def make_app(data: Path, port: int):
    from webmanager import create_app

    updater = data / "updater"
    (updater / "requests").mkdir(parents=True)
    settings_file = data / "webmanager.env"
    settings_file.write_text(
        "# Made-up settings for the demo.\n"
        f"WEBMANAGER_HOST={HOST}\nWEBMANAGER_PORT={port}\nWEBMANAGER_SITE_BASE_DOMAIN={BASE_DOMAIN}\n"
        "WEBMANAGER_SITE_PUBLIC_SCHEME=http\nWEBMANAGER_APPS_ENABLED=1\nWEBMANAGER_BACKUP_KEEP=14\n",
        encoding="utf-8")
    (updater / "status.json").write_text(json.dumps({
        "state": "available", "installed_commit": "b0044dd1c2e94f7a8d3b6a5c4e3f2a1b0c9d8e7f",
        "available_commit": "7c1e9a4f5b2d8c6e0a3f1b9d7e5c3a2f4b6d8e0a", "update_available": True,
        "message": "A newer WebManager is ready to install.",
        "checked_at": (datetime.now(timezone.utc) - timedelta(minutes=12)).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "repository": "https://github.com/coolguy1333/WebManager.git", "branch": "main", "auto_install": False,
    }), encoding="utf-8")
    return create_app({
        "INSTANCE_PATH": str(data / "data"),
        "HOST": HOST, "PORT": port, "DEBUG": False,
        "BACKGROUND_TASKS": False,  # no workers: nothing polls, syncs, backs up or delivers
        "WATCHDOG_ENABLED": False, "AUTO_REFRESH_ENABLED": False,
        "SESSION_COOKIE_SECURE": False, "TRUST_PROXY": False,
        "SITE_BASE_DOMAIN": BASE_DOMAIN, "SITE_PUBLIC_SCHEME": "http",
        "SITE_PORT_MIN": 8100, "SITE_PORT_MAX": 8999, "SITE_GATEWAY_PORT": 8090,
        "NGINX_BINARY": "nginx", "NGINX_START_WAIT_SECONDS": 0,
        # Not real credentials: the Google button shows, and /auth/google is turned off below.
        "GOOGLE_CLIENT_ID": "demo-not-real.apps.googleusercontent.com", "GOOGLE_CLIENT_SECRET": "demo-not-real",
        "GOOGLE_REDIRECT_URI": f"http://{HOST}:{port}/auth/google/callback",
        "GOOGLE_ALLOWED_EMAILS": "nobody@demo.invalid", "GOOGLE_ALLOWED_DOMAINS": "",
        "APPS_ENABLED": True, "CONTAINER_RUNTIME": "docker",
        "PROGRAM_UPDATE_STATUS_FILE": str(updater / "status.json"),
        "PROGRAM_UPDATE_REQUEST_FILE": str(updater / "requests" / "install.commit"),
        "PROGRAM_UPDATE_CHECK_REQUEST_FILE": str(updater / "requests" / "check"),
        "PROGRAM_UPDATE_AUTO_FILE": str(updater / "requests" / "auto"),
        "SETTINGS_FILE": str(settings_file),
        "UPDATE_REPOSITORY": "", "UPDATE_BRANCH": "",
        "MESH_PEERS": "", "MESH_TOKEN": os.urandom(24).hex(), "REPLICA_OF": "", "STATUS_TOKEN": "", "STATUS_ALLOW": "",
        "LAN_GIT_HOSTS": "",
    })


# ---------------------------------------------------------------------------
# Made-up data
# ---------------------------------------------------------------------------
PEOPLE = [
    # username, display name, email, what they are for
    ("avery", "Avery Admin", "avery.admin@demo.invalid", "Super admin: sees everything, including System"),
    ("riley", "Riley Rivera", "riley.rivera@demo.invalid", "A regular person on a plan near its limits"),
    ("nora", "Nora Newcomer", "nora.newcomer@demo.invalid", "A new person with no sites yet (sees the welcome guide)"),
    ("tariq", "Tariq Teammate", "tariq.teammate@demo.invalid", "In Riley's team: sees the sites shared with it"),
]
LONG_ERROR = (
    "nginx: [emerg] unexpected \"}\" in /var/lib/webmanager/nginx/sites/broken-build.conf:41 while reading the "
    "generated configuration for broken-build.sites.demo.invalid "
    "(/var/lib/webmanager/repositories/7/packages/frontend/dist/really/deeply/nested/output/folder/index.html)"
)
BUILD_ERROR = (
    "The image didn't build.\nStep 5/9 : RUN pip install --no-cache-dir -r requirements.txt\n"
    "ERROR: Could not find a version that satisfies the requirement flask-totally-made-up==9.9.9 "
    "(from versions: none)\nERROR: No matching distribution found for flask-totally-made-up==9.9.9"
)


def _git(folder: Path, *arguments):
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=Demo", "-c", "user.email=demo@demo.invalid",
                    "-c", "commit.gpgsign=false", *arguments], capture_output=True, check=False)


def make_checkout(app, repository_id: int, layout: str) -> Path:
    """A made-up source folder (with local Git history when Git is installed)."""
    examples = ROOT / "webmanager" / "doc_examples"
    folder = Path(app.config["REPOSITORY_ROOT"]) / str(repository_id)
    folder.mkdir(parents=True)
    if layout == "static":
        shutil.copytree(examples / "static", folder, dirs_exist_ok=True)
    elif layout == "monorepo":
        shutil.copytree(examples / "static", folder / "website", dirs_exist_ok=True)
        shutil.copytree(examples / "static", folder / "packages" / "docs" / "dist", dirs_exist_ok=True)
        shutil.copytree(examples / "node", folder / "services" / "api", dirs_exist_ok=True)
        (folder / "services" / "half-done").mkdir(parents=True)
        (folder / "services" / "half-done" / "Dockerfile").write_text("FROM python:3.13-slim\n", encoding="utf-8")
        (folder / "README.md").write_text("# Monorepo\n", encoding="utf-8")
    else:
        shutil.copytree(examples / layout, folder, dirs_exist_ok=True)
    if shutil.which("git"):
        _git(folder, "init", "-q", "-b", "main")
        _git(folder, "add", "-A")
        _git(folder, "commit", "-q", "-m", "Made-up history for the demo")
    return folder


def seed(app, port: int) -> dict:
    """Fill the temporary database. Returns {"people": ..., "pages": ...}."""
    from werkzeug.security import generate_password_hash

    from webmanager import accounts, activity, backups, github, own_domains
    from webmanager.db import get_db, set_setting

    rng = random.Random(7)
    now = datetime.now(timezone.utc)

    def stamp(**ago) -> str:
        return (now - timedelta(**ago)).strftime("%Y-%m-%d %H:%M:%S")

    with app.app_context():
        db = get_db()

        def user(username, name, email, *, admin=False, active=True, welcomed=True, days=60, plan=None):
            return db.execute(
                "INSERT INTO users (username, password_hash, email, display_name, auth_provider, is_admin, is_active, "
                "welcomed_at, created_at, last_login_at, plan_id) VALUES (?, ?, ?, ?, 'password', ?, ?, ?, ?, ?, ?)",
                (username, generate_password_hash(os.urandom(16).hex()), email, name, int(admin), int(active),
                 stamp(days=days) if welcomed else None, stamp(days=days), stamp(hours=rng.randint(1, 400)), plan),
            ).lastrowid

        # Plans: the three WebManager starts with, plus one Riley is close to filling.
        hobby = db.execute(
            "INSERT INTO plans (name, max_sites, max_apps, max_sources, can_host_apps, position, max_app_memory_mb, "
            "max_app_cpus, can_add_domains, max_domains) VALUES ('Hobby', 7, 2, 4, 1, 4, 512, 1, 1, 2)").lastrowid
        plan_ids = {row["name"]: row["id"] for row in db.execute("SELECT id, name FROM plans")}

        ids = {}
        ids["avery"] = user("avery", "Avery Admin", "avery.admin@demo.invalid", admin=True, days=400)
        ids["riley"] = user("riley", "Riley Rivera", "riley.rivera@demo.invalid", plan=hobby, days=120)
        ids["nora"] = user("nora", "Nora Newcomer", "nora.newcomer@demo.invalid", welcomed=False, days=0,
                           plan=plan_ids.get("Starter"))
        ids["tariq"] = user("tariq", "Tariq Teammate", "tariq.teammate@demo.invalid", days=45)
        # More people, so the admin lists are long, with awkward names.
        extras = [
            ("Bartholomew Featherstonehaugh-Cholmondeley the Third", "bartholomew.featherstonehaugh-cholmondeley"
             "@a-very-long-department-name.university.demo.invalid"),
            ("李小龙", "li.xiaolong@demo.invalid"), ("Zoë Ångström", "zoe.angstrom@demo.invalid"),
            ("", "no-name-given@demo.invalid"), ("Sam O'Neil", "sam.oneil@demo.invalid"),
            ("Priya Patel", "priya.patel@demo.invalid"), ("Mohammed Al-Farsi", "mohammed.alfarsi@demo.invalid"),
            ("Ingrid Johansson", "ingrid@demo.invalid"), ("Kofi Mensah", "kofi.mensah@demo.invalid"),
            ("Chloé Lefèvre", "chloe.lefevre@demo.invalid"), ("Diego Hernández", "diego@demo.invalid"),
            ("Yuki Tanaka", "yuki.tanaka@demo.invalid"),
        ]
        for index, (name, email) in enumerate(extras):
            ids[f"extra{index}"] = user(f"person{index}", name or None, email, active=index != 4,
                                        plan=list(plan_ids.values())[index % len(plan_ids)], days=10 + index * 9)
        db.execute("UPDATE users SET max_sites = 2 WHERE id = ?", (ids["extra5"],))

        # Sign-in ways, email and GitHub: switched on so their pages show, with made-up values.
        for key, value in {"signin_password": "1", "signin_email_link": "1", "signin_github": "1",
                           "signup_open": "1", "smtp_host": "mail.demo.invalid", "smtp_port": "587",
                           "smtp_security": "starttls", "smtp_from": "webmanager@demo.invalid",
                           "contact_email": "help@demo.invalid", "mail_mode": "smtp"}.items():
            set_setting(db, key, value)
        github.save_settings(db, "Iv1.d3m0d3m0d3m0d3m0", "0" * 40)
        db.execute("UPDATE users SET github_token = ?, github_login = 'riley-demo', github_connected_at = ?, "
                   "github_kind = 'oauth' WHERE id = ?", (github.encrypt("demo-not-a-token"), stamp(days=30), ids["riley"]))
        db.execute("UPDATE users SET notify_webhook_url = 'https://hooks.demo.invalid/services/T0000/B0000/"
                   "a-long-made-up-webhook-address-that-goes-on-for-a-while', notify_prefs = ? WHERE id = ?",
                   (json.dumps({"webhook": ["sites", "sources"], "email": ["sites"]}), ids["riley"]))
        set_setting(db, "notify_webhook_url", "https://hooks.demo.invalid/services/server-alerts")

        # Shared domains, and Riley's own (one proved, one waiting).
        shared = db.execute("SELECT id FROM domains WHERE name = ?", (BASE_DOMAIN,)).fetchone()
        shared_id = shared["id"] if shared else db.execute(
            "INSERT INTO domains (name, is_default) VALUES (?, 1)", (BASE_DOMAIN,)).lastrowid
        staff_id = db.execute("INSERT INTO domains (name, is_default, access) VALUES ('staff.demo.invalid', 0, 'admins')"
                              ).lastrowid
        db.execute("INSERT INTO domains (name, is_default, access) VALUES "
                   "('a-much-longer-shared-domain-name-for-layout.demo.invalid', 0, 'chosen')")
        riley_row = db.execute("SELECT * FROM users WHERE id = ?", (ids["riley"],)).fetchone()
        proved = own_domains.add(db, riley_row, "rileyrivera.example")
        db.execute("UPDATE domains SET verified_at = ? WHERE id = ?", (stamp(days=20), proved))
        waiting = own_domains.add(db, riley_row, "shop.rileys-very-long-second-domain.example")
        db.execute("UPDATE domains SET verify_error = ?, verify_checked_at = ?, created_at = ? WHERE id = ?",
                   ("No TXT record found at _webmanager.shop.rileys-very-long-second-domain.example yet.",
                    stamp(minutes=40), stamp(days=3), waiting))
        db.execute("INSERT INTO blocked_domains (name) VALUES ('blocked.demo.invalid')")
        db.execute("INSERT INTO dashboard_domains (name, is_primary) VALUES ('dashboard.demo.invalid', 0)")

        # Sources.
        def source(owner, name, url, layout, **columns):
            repository_id = db.execute(
                "INSERT INTO repositories (user_id, name, url, branch, local_path, status, current_commit, "
                "last_checked_at, last_refreshed_at, created_at) VALUES (?, ?, ?, 'main', '', 'ready', ?, ?, ?, ?)",
                (owner, name, url, "%040x" % rng.getrandbits(160), stamp(minutes=rng.randint(2, 50)),
                 stamp(days=rng.randint(1, 9)), stamp(days=rng.randint(20, 90)))).lastrowid
            folder = make_checkout(app, repository_id, layout)
            columns["local_path"] = str(folder)
            db.execute(f"UPDATE repositories SET {', '.join(f'{key} = ?' for key in columns)} WHERE id = ?",
                       (*columns.values(), repository_id))
            return repository_id

        repos = {
            "portfolio": source(ids["riley"], "portfolio", "https://github.com/riley-demo/portfolio.git", "static",
                                auto_refresh_minutes=15, next_refresh_at=stamp(minutes=-9), update_mode="auto"),
            "monorepo": source(
                ids["riley"], "a-repository-with-a-really-long-name-for-layout-testing-purposes",
                "https://github.com/riley-demo/a-repository-with-a-really-long-name-for-layout-testing-purposes.git",
                "monorepo", pending_commit="%040x" % rng.getrandbits(160), pending_at=stamp(hours=3),
                update_state="pending", auto_refresh_minutes=60, next_refresh_at=stamp(minutes=-31)),
            "monitor": source(ids["riley"], "uptime-monitor", "git@github.com:riley-demo/uptime-monitor.git", "node"),
            "recipes": source(ids["riley"], "recipe-api", "https://git.demo.invalid/riley/recipe-api.git", "python",
                              update_state="error", update_error="Could not reach git.demo.invalid: the server "
                              "didn't answer within 30 seconds (fatal: unable to access "
                              "'https://git.demo.invalid/riley/recipe-api.git/': Failed to connect).",
                              status="error", error="The last check for updates failed."),
            "company": source(ids["avery"], "company-site", "https://github.com/demo-org/company-site.git", "static"),
            "board": source(ids["avery"], "status-board", "https://github.com/demo-org/status-board.git", "node"),
            "person": source(ids["extra5"], "priyas-garden", "https://github.com/priya-demo/garden.git", "static"),
        }
        db.commit()

    # Sites and apps are made the way people make them: through the real pages.
    client = app.test_client()

    def as_user(username):
        with client.session_transaction() as session:
            session.clear()
            session["user_id"] = ids[username]
            session["_csrf_token"] = "demo-seed"

    def post(path, **form):
        response = client.post(path, data={"_csrf_token": "demo-seed", **form})
        if response.status_code >= 400:
            raise SystemExit(f"Seeding failed at {path}: HTTP {response.status_code}")
        return response

    def site_id_named(name):
        with app.app_context():
            row = get_db().execute("SELECT id FROM sites WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise SystemExit(f"Seeding failed: the site {name!r} wasn't made.")
        return row["id"]

    def static_site(repository, name, folder=".", **form):
        post(f"/repositories/{repos[repository]}/deploy", site_name=name, folder=folder, spa_fallback="on", **form)
        return site_id_named(name)

    def app_site(repository, name, slug, folder="."):
        post(f"/repositories/{repos[repository]}/deploy-app", site_name=name, slug=slug, folder=folder)
        return site_id_named(name)

    sites = {}
    as_user("riley")
    sites["portfolio"] = static_site("portfolio", "Portfolio")
    sites["long"] = static_site(
        "monorepo", "A site with a really long name that should wrap neatly on phones", folder="website")
    sites["broken"] = static_site("monorepo", "Broken Build", folder="packages/docs/dist")
    sites["blog"] = static_site("portfolio", "Old Blog", folder="about")
    sites["monitor"] = app_site("monitor", "Uptime Monitor", "uptime")
    sites["recipes"] = app_site("recipes", "Recipe API", "recipes")
    as_user("avery")
    sites["company"] = static_site("company", "Company Site")
    sites["board"] = app_site("board", "Status Board", "status")
    as_user("extra5")
    sites["garden"] = static_site("person", "Priya's Garden")

    with app.app_context():
        db = get_db()
        from webmanager.apps import encrypt_env

        db.execute("UPDATE sites SET status = 'error', last_error = ? WHERE id = ?", (LONG_ERROR, sites["broken"]))
        db.execute("UPDATE sites SET status = 'stopped' WHERE id = ?", (sites["blog"],))
        db.execute("UPDATE sites SET status = 'error', runtime_backend = 'container', last_error = ? WHERE id = ?",
                   (BUILD_ERROR, sites["recipes"]))
        db.execute("UPDATE sites SET status = 'stopped', runtime_backend = 'container' WHERE id = ?",
                   (sites["board"],))
        db.execute("UPDATE sites SET status = 'running', runtime_backend = 'container', app_memory_mb = 384, "
                   "app_cpus = 0.75, app_env = ? WHERE id = ?",
                   (encrypt_env({"CHECK_INTERVAL_SECONDS": "60", "ALERT_EMAIL": "riley.rivera@demo.invalid"},
                                app.config["SECRET_KEY"]), sites["monitor"]))
        add_container(sites["monitor"], memory_mb=384, cpus=0.75, load=0.86, restarts=3)
        add_container(sites["board"], status="exited")
        add_container(sites["recipes"], status="exited", restarts=5)  # its build failed: nothing is running
        # Riley's own domain on the portfolio, as a second address.
        db.execute("INSERT INTO site_domain_aliases (site_id, domain_id, use_domain_root) VALUES (?, ?, 1)",
                   (sites["portfolio"], proved))
        db.execute("UPDATE sites SET created_at = ? WHERE id = ?", (stamp(days=80), sites["portfolio"]))
        # Uptime history, with a bad week for the monitor.
        for site_id in sites.values():
            for day in range(30):
                checks = 1440
                failures = rng.choice((0, 0, 0, 0, 2, 9)) if site_id != sites["broken"] else rng.randint(200, 900)
                db.execute("INSERT OR REPLACE INTO site_uptime (site_id, day, checks, failures) VALUES (?, ?, ?, ?)",
                           (site_id, (now - timedelta(days=day)).strftime("%Y-%m-%d"), checks, failures))
        db.commit()
        hostnames = {row["id"]: (f"{row['slug']}.{BASE_DOMAIN}") for row in db.execute("SELECT id, slug FROM sites")}

    # Teams, sharing and feedback, also through the real pages.
    as_user("riley")
    post("/teams", name="Studio")
    post("/teams", name="A team with quite a long name, for the layout")
    post("/teams/1/members", email="tariq.teammate@demo.invalid")
    post("/teams/1/members", email="priya.patel@demo.invalid")
    post("/teams/1/members", email="bartholomew.featherstonehaugh-cholmondeley"
                                   "@a-very-long-department-name.university.demo.invalid")
    post(f"/sites/{sites['portfolio']}/shares", team_id="1", role="operator")
    post(f"/sites/{sites['long']}/shares", team_id="1", role="viewer")
    post(f"/sites/{sites['portfolio']}/shares", email="yuki.tanaka@demo.invalid", role="viewer")  # not Nora: she has nothing yet
    post("/feedback", category="problem", subject="The deploy button stayed grey after my build finished",
         message="I pushed a fix and the source page said \"Update ready\", but the Deploy button stayed grey "
                 "until I reloaded.\n\nSteps:\n1. Push to main\n2. Open Sources\n3. Wait\n\nIt's not urgent, "
                 "reloading works.", site_id=str(sites["portfolio"]), rating="4")
    post("/feedback", category="idea", subject="Dark mode for the traffic charts", message="The charts are a bit "
         "bright at night. Could they follow the theme?", rating="5")
    post("/feedback", category="question", subject="Can I point two domains at one site, and does a very long "
         "subject line like this one wrap properly?", message="Asking for a friend.")
    as_user("tariq")
    post("/feedback", category="other", subject="Thanks!", message="Sharing sites with a team works really well.")
    as_user("avery")
    post("/feedback/1/reply", body="Thanks for the clear steps. That's fixed in the next update: the page now "
                                   "refreshes the button by itself.\n\nAnything else, just reply here.")
    post("/feedback/2/status", status="closed")
    as_user("riley")
    post("/feedback/1/reply", body="Great, thank you!")
    with client.session_transaction() as session:
        session.clear()

    with app.app_context():
        db = get_db()
        riley = db.execute("SELECT * FROM users WHERE id = ?", (ids["riley"],)).fetchone()
        avery = db.execute("SELECT * FROM users WHERE id = ?", (ids["avery"],)).fetchone()
        activity.record(db, "Signed in", user=avery)
        activity.record(db, "Changed a setting", "WEBMANAGER_BACKUP_KEEP: 7 → 14", user=avery, path="/admin/settings")
        activity.record(db, "Deployed a site", "Portfolio (portfolio.sites.demo.invalid)", user=riley)
        activity.record(db, "Started a site", "Broken Build: " + LONG_ERROR, user=riley, ok=False)
        activity.record(db, "Backup made", "webmanager-20261213-020105.tar.gz (48 KB)")
        activity.record(db, "Site not answering", "Recipe API (recipes.sites.demo.invalid) has not answered for "
                                                  "5 minutes. The container exited with code 1.", ok=False)
        for index in range(40):
            activity.record(db, rng.choice(("Checked a source for updates", "Restarted a site", "Saved settings",
                                            "Signed in", "Added a team member")),
                            rng.choice((None, "Old Blog", "uptime-monitor", "Studio")),
                            user=rng.choice((riley, avery, None)), ok=rng.random() > 0.1)
        db.execute("UPDATE activity SET created_at = datetime('now', '-' || (((SELECT MAX(id) FROM activity) - id) "
                   "* 37) || ' minutes')")
        accounts.ensure_columns(db)
        db.commit()

        # A few backups (one real, older ones copied from it).
        newest = backups.create_backup(app, "demo")
        for days, label in ((1, "020105"), (2, "020104"), (9, "020107")):
            when = now - timedelta(days=days)
            copy = newest.with_name(f"webmanager-{when:%Y%m%d}-{label}.tar.gz")
            shutil.copy2(newest, copy)
            os.utime(copy, (when.timestamp(), when.timestamp()))

        # A month of made-up traffic.
        lines = []
        agents = ("Mozilla/5.0 (X11; Linux x86_64) Firefox/133.0", "Mozilla/5.0 (iPhone) Safari/605.1.15",
                  "curl/8.11.0")
        for day in range(30):
            for site_id, host in hostnames.items():
                busy = {sites["portfolio"]: 40, sites["monitor"]: 25, sites["company"]: 60}.get(site_id, 6)
                for _ in range(rng.randint(busy // 2, busy)):
                    moment = now - timedelta(days=day, seconds=rng.randint(0, 80000))
                    lines.append((moment, json.dumps({
                        "time": moment.strftime("%Y-%m-%dT%H:%M:%S+00:00"), "host": host,
                        "status": rng.choice((200, 200, 200, 200, 304, 404, 500)), "bytes": rng.randint(300, 90000),
                        "request_time": round(rng.random() / 4, 3), "client": f"203.0.113.{rng.randint(1, 60)}",
                        "method": "GET", "uri": rng.choice(("/", "/about/", "/style.css", "/api/checks",
                                                            "/a/very/long/path/that/keeps/going/and/going/index.html"
                                                            "?utm_source=newsletter&utm_campaign=winter-2026")),
                        "referer": "", "agent": rng.choice(agents)})))
        lines.sort(key=lambda item: item[0])
        (Path(app.config["NGINX_ROOT"]) / "access.log").write_text(
            "\n".join(line for _moment, line in lines) + "\n", encoding="utf-8")
        for site_id in (sites["broken"], sites["portfolio"]):
            (Path(app.config["LOG_ROOT"]) / f"site-{site_id}.log").write_text(
                "\n".join(f"{stamp(minutes=90 - index)} {LONG_ERROR if index % 4 == 0 else 'reloaded the web server'}"
                          for index in range(12)) + "\n", encoding="utf-8")

        # Two other servers in the group (made up; nothing polls them).
        hub = app.extensions["mesh_hub"]
        for url, remote in {
            PEER_A: {"reachable": True, "error": None, "hint": None, "checked_at": time.time() - 20,
                     "last_ok_at": time.time() - 20,
                     "data": {"hostname": "webmanager-replica-with-a-long-hostname", "version": "b0044dd1c2e9",
                              "role": "replica", "replica_number": 1, "update_state": "current",
                              "sites": {"total": 9, "running": 8}, "apps_enabled": True,
                              "apps": {"total": 3, "running": 2}, "cpu_percent": 7.5, "memory_percent": 41.0,
                              "disk_percent": 63.2, "auto_install": True}},
            PEER_B: {"reachable": False, "error": "Timed out after 5 seconds.", "checked_at": time.time() - 15,
                     "hint": "Check that the server is on and that its firewall allows this one.",
                     "last_ok_at": time.time() - 86400 * 2, "data": {"hostname": "old-backup-box", "role": "replica",
                                                                     "version": "96eb7da66824"}},
        }.items():
            hub.urls.append(url)
            hub.saved_urls.add(url)
            hub._remote[url] = remote

        # Riley connected Claude last week (made up: no token for it exists anywhere).
        from webmanager import mcp_oauth

        claude = mcp_oauth.register_client(db, {"client_name": "Claude", "redirect_uris": [
            mcp_oauth.DEFAULT_REDIRECTS[0]]})["client_id"]
        db.execute(
            "INSERT INTO mcp_grants (id, client_id, user_id, resource, scope, created_at) "
            "VALUES ('gdemo', ?, ?, 'demo', 'read write', ?)", (claude, ids["riley"], int(time.time()) - 6 * 86400))
        db.execute("INSERT INTO mcp_tokens (token_hash, grant_id, kind, expires_at) VALUES ('demo', 'gdemo', "
                   "'refresh', ?)", (int(time.time()) + 86400,))
        db.commit()

        pages = build_pages(db, ids, sites, repos, claude)
    return {"ids": ids, "pages": pages, "sites": sites}


def build_pages(db, ids, sites, repos, claude) -> dict:
    """Every page worth looking at, by who can open it (for tests/ui_shots.py
    and the browser check)."""
    thread = db.execute("SELECT id FROM feedback ORDER BY id LIMIT 1").fetchone()["id"]
    person = {
        "dashboard": "/",
        "dashboard-sources": "/?view=sources",
        "new-site": "/new",
        "github-repositories": "/github/repositories",
        "select-folder": f"/repositories/{repos['monorepo']}/select",
        "select-folder-app": f"/repositories/{repos['monitor']}/select",
        "site-detail": f"/sites/{sites['portfolio']}",
        "site-detail-long-name": f"/sites/{sites['long']}",
        "site-detail-error": f"/sites/{sites['broken']}",
        "site-detail-stopped": f"/sites/{sites['blog']}",
        "site-settings": f"/sites/{sites['portfolio']}/settings",
        "config-editor": f"/sites/{sites['portfolio']}/config",
        "app-detail": f"/sites/{sites['monitor']}",
        "app-detail-error": f"/sites/{sites['recipes']}",
        "app-settings": f"/sites/{sites['monitor']}/settings",
        "app-resources": f"/sites/{sites['monitor']}/resources",
        "app-variables": f"/sites/{sites['monitor']}/variables",
        "analytics": "/analytics",
        "analytics-one-site": f"/analytics?site={sites['portfolio']}&days=7",
        "account": "/account",
        # The page where someone lets Claude in (it normally opens from Claude).
        "connect-claude": "/oauth/authorize?" + urlencode({
            "client_id": claude, "redirect_uri": "https://claude.ai/api/mcp/auth_callback", "response_type": "code",
            "code_challenge": "c" * 43, "code_challenge_method": "S256", "state": "demo"}),
        "teams": "/teams",
        "feedback": "/feedback",
        "feedback-thread": f"/feedback/{thread}",
        "docs": "/docs",
        "license": "/license",
        "welcome": "/welcome",
        "error-404": "/this-page-does-not-exist",
        "error-403": "/admin/",
        "error-500": "/demo/error-500",
    }
    admin = {
        "dashboard": "/",
        "site-detail-someone-elses": f"/sites/{sites['garden']}",
        "app-detail-stopped": f"/sites/{sites['board']}",
        "account": "/account",
        "admin-people": "/admin/",
        "admin-plans": "/admin/?section=plans",
        "admin-teams": "/admin/?section=teams",
        "admin-apps": "/admin/apps",
        "admin-domains": "/admin/domains",
        "admin-access": "/admin/access",
        "admin-activity": "/admin/activity",
        "connect-claude-as-admin": person["connect-claude"],
        "feedback-inbox": "/feedback/inbox",
        "feedback-thread-as-staff": f"/feedback/{thread}",
        "failover-banner": "/demo/failover/on?next=/",
        **{f"system-{tab}": f"/admin/?section=updates#{tab}" for tab in (
            "health", "updates", "servers", "backups", "site-updates", "apps", "settings", "notifications")},
    }
    return {
        "signed-out": {
            "login": "/auth/login", "signup": "/auth/signup", "forgot": "/auth/forgot",
            "reset": "/demo/link/reset", "email-link": "/demo/link/email-link",
            "email-link-new-account": "/demo/link/email-link-new", "confirm": "/demo/link/confirm",
            "check-inbox": "/demo/check-inbox", "error-401-signed-out": "/demo/error-401", "license": "/license",
        },
        "riley": person,
        "nora": {"dashboard-empty": "/", "welcome": "/welcome", "account-starter-plan": "/account",
                 "analytics-empty": "/analytics", "teams-empty": "/teams", "feedback-empty": "/feedback",
                 "new-site-first": "/new"},
        "tariq": {"dashboard-shared-sites": "/", "teams-as-member": "/teams",
                  "site-detail-shared": f"/sites/{sites['portfolio']}"},
        "avery": admin,
    }


# ---------------------------------------------------------------------------
# Routes that exist only here
# ---------------------------------------------------------------------------
def add_demo_routes(app, seeded):
    from flask import Blueprint, abort, redirect, render_template, render_template_string, request, session

    from webmanager import accounts, failover, replication
    from webmanager.db import get_db

    bp = Blueprint("demo", __name__, url_prefix="/demo")

    def person_id(username):
        if username not in seeded.get("ids", {}):
            abort(404)
        return seeded["ids"][username]

    def local_target(default="/"):
        target = request.args.get("next") or default
        return target if target.startswith("/") and not target.startswith("//") else default

    @bp.get("/")
    def index():
        return render_template_string(
            """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>WebManager demo</title>
<link rel="stylesheet" href="{{ url_for('static', filename='app.css') }}"></head>
<body class="signed-out"><main class="auth-shell"><div class="card"><div class="card-body">
<h1>WebManager demo</h1>
<p class="hint">Made-up data in a temporary folder. Nothing here reaches a real server, and it's all deleted
when the demo stops.</p>
<ul class="stack-list">
{% for username, name, email, what in people %}
<li><a class="btn btn-primary" href="{{ url_for('demo.sign_in', username=username) }}">Sign in as {{ name }}</a>
<p class="hint">{{ what }}</p></li>
{% endfor %}
</ul>
<p><a href="{{ url_for('demo.sign_out') }}">Sign out</a> · <a href="{{ url_for('demo.pages') }}">Every page (JSON)</a>
· <a href="{{ url_for('demo.outbox') }}">Emails the demo didn't send (JSON)</a></p>
</div></div></main></body></html>""", people=PEOPLE)

    @bp.get("/sign-in/<username>")
    def sign_in(username):
        user_id = person_id(username)
        session.clear()
        session["user_id"] = user_id
        return redirect(local_target())

    @bp.get("/sign-out")
    def sign_out():
        session.clear()
        return redirect(local_target("/demo/"))

    @bp.get("/pages.json")
    def pages():
        return seeded["pages"]

    @bp.get("/outbox.json")
    def outbox():
        return {"emails": OUTBOX}

    @bp.get("/error-500")
    def error_500():
        raise RuntimeError("A made-up error, to show the error page.")

    @bp.get("/error-401")
    def error_401():
        abort(401)

    @bp.get("/check-inbox")
    def check_inbox():
        return render_template("auth/check_inbox.html", title="Check your email", message=accounts.CHECK_INBOX)

    @bp.get("/link/<kind>")
    def link(kind):
        """Open a page that normally needs a link from an email."""
        database = get_db()
        riley = database.execute("SELECT * FROM users WHERE id = ?", (person_id("riley"),)).fetchone()
        session.clear()
        if kind == "reset":
            accounts.send_reset(database, riley)
        elif kind == "confirm":
            accounts.send_verification(database, riley)
        elif kind == "email-link":
            accounts.send_signin_link(database, riley["email"], riley)
        elif kind == "email-link-new":
            accounts.send_signin_link(database, "someone.new@demo.invalid", None)
        else:
            abort(404)
        address = next(word for word in OUTBOX[-1]["body"].split() if word.startswith("http"))
        return redirect("/" + address.split("/", 3)[3])

    @bp.get("/failover/<state>")
    def failover_banner(state):
        """Show (on) or hide (off) the banner a server shows after taking over."""
        if state == "on":
            failover.write_promoted_marker(app, PEER_A, "system page", time.time() - 40, time.time() - 95)
        elif state == "off":
            replication.promoted_marker(app).unlink(missing_ok=True)
        else:
            abort(404)
        return redirect(local_target())

    app.register_blueprint(bp)

    @app.before_request
    def no_outside_sign_in():
        # These pages hand the browser to Google or GitHub; the demo doesn't.
        if request.path in ("/auth/google", "/auth/github", "/github/connect"):
            return render_template("error.html", title="Not in the demo", error_code=404,
                                   message="The demo doesn't talk to Google or GitHub. Use a sign-in link from "
                                           "/demo/ instead."), 404
        return None


# ---------------------------------------------------------------------------
def start(port: int = DEFAULT_PORT):
    """Check, seed and return (app, port, temporary folder). Used by main()
    and by tests/ui_shots.py."""
    signs = production_signs()
    if signs:
        raise SystemExit("The demo refuses to run here, because this looks like a real WebManager:\n  - "
                         + "\n  - ".join(signs))
    if port == 0:
        with socket.socket() as probe:
            probe.bind((HOST, 0))
            port = probe.getsockname()[1]
    temporary = tempfile.TemporaryDirectory(prefix="webmanager-demo-")
    data = Path(temporary.name)
    # No real settings, and no proxy: a proxy on this machine would carry a request outside for us.
    for name in [name for name in os.environ if name.startswith("WEBMANAGER_") or name.lower().endswith("_proxy")]:
        del os.environ[name]
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "*"
    # Deploy keys and Git settings come from $HOME: use an empty one.
    (data / "home").mkdir()
    os.environ["HOME"] = str(data / "home")
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
    block_network()
    block_programs()
    sys.path.insert(0, str(ROOT))
    install_stand_ins()
    install_service_stand_ins()
    app = make_app(data, port)
    seeded = {}
    add_demo_routes(app, seeded)  # before the first request, which seeding makes
    seeded.update(seed(app, port))
    return app, port, temporary


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"port on 127.0.0.1 (default {DEFAULT_PORT}; "
                                                                       "0 picks a free one)")
    arguments = parser.parse_args()
    app, port, temporary = start(arguments.port)
    print(f"WebManager demo: http://{HOST}:{port}/demo/  (made-up data in {temporary.name}; Ctrl+C stops it)",
          flush=True)
    # Stopped by a test or the browser check (SIGTERM), not only by Ctrl+C: leave
    # through the "finally" below either way, so the temporary folder is removed.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        try:
            from waitress import serve
        except ModuleNotFoundError:
            app.run(host=HOST, port=port, use_reloader=False)
        else:
            serve(app, host=HOST, port=port, threads=8, _quiet=True)
    except KeyboardInterrupt:
        pass
    finally:
        temporary.cleanup()


if __name__ == "__main__":
    main()
