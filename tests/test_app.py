import os
import json
import shutil
import socket
import sqlite3
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from flask import redirect

from webmanager import create_app, db
from webmanager.analytics import site_analytics
from webmanager.auth import oauth
from webmanager.db import get_db
from webmanager.domains import default_domain
from webmanager.git_service import (
    GitError,
    clone_repository,
    find_index_folders,
    resolve_folder,
    validate_repo_url,
)
from webmanager.nginx import (
    NginxConfigError,
    build_main_config,
    build_site_config,
    config_uses_port,
    route_site_config,
    validate_site_config,
)
from webmanager import services
from webmanager.services import RuntimeErrorDetail, allocate_port


def recent(minutes=0):
    """An access-log time a few minutes ago (Analytics keeps 90 days)."""
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) - timedelta(minutes=10 - minutes)).isoformat()


class WebManagerTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        root = Path(self.temp_directory.name)
        self.app = create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "test-secret",
                # Each test gets its own data folder, so nothing one test
                # leaves behind (a token, a marker file) reaches another.
                "INSTANCE_PATH": str(root / "data"),
                "DATABASE": str(root / "test.sqlite3"),
                "REPOSITORY_ROOT": str(root / "repositories"),
                "NGINX_ROOT": str(root / "nginx"),
                "LOG_ROOT": str(root / "logs"),
                "SITE_PORT_MIN": 43100,
                "SITE_PORT_MAX": 43120,
                "SITE_GATEWAY_PORT": 43099,
                "SITE_BASE_DOMAIN": "webmanager.example",
                "SITE_PUBLIC_SCHEME": "https",
                "NGINX_BINARY": "definitely-not-installed-nginx",
                # Stand-in Nginx scripts never write a pid file to wait for.
                "NGINX_START_WAIT_SECONDS": 0,
                "GOOGLE_CLIENT_ID": "test-client.apps.googleusercontent.com",
                "GOOGLE_CLIENT_SECRET": "test-client-secret",
                "GOOGLE_REDIRECT_URI": "https://webmanager.example/auth/google/callback",
                "PROGRAM_UPDATE_STATUS_FILE": str(root / "update-status.json"),
                "PROGRAM_UPDATE_REQUEST_FILE": str(
                    root / "update-requests" / "install.commit"
                ),
                "PROGRAM_UPDATE_CHECK_REQUEST_FILE": str(
                    root / "update-requests" / "check"
                ),
            }
        )
        self.client = self.app.test_client()
        with self.app.app_context():
            self.google_oauth = oauth.google
        # The site ports above (43099-43120) sit in Linux's ephemeral range, so on a busy shared CI
        # runner another job's connection can briefly hold one and a test fails with "Port 43100 is
        # already in use". Treat that range as free; other ports are still checked for real.
        real_port_is_available = services.port_is_available

        def port_is_available(port):
            return 43099 <= port <= 43120 or real_port_is_available(port)

        for target in (
            "webmanager.services.port_is_available",
            "webmanager.deployments.port_is_available",
        ):
            patcher = patch(target, side_effect=port_is_available)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp_directory.cleanup()

    def csrf(self):
        with self.client.session_transaction() as session:
            session["_csrf_token"] = "test-csrf"
        return "test-csrf"

    def add_user(
        self,
        username,
        email=None,
        google_sub=None,
        *,
        is_admin=False,
        is_active=True,
        welcomed=True,
    ):
        # An established account; welcomed=False is someone who hasn't seen
        # the getting-started guide yet.
        with self.app.app_context():
            database = get_db()
            cursor = database.execute(
                """
                INSERT INTO users (
                    username, password_hash, email, google_sub, auth_provider,
                    is_admin, is_active, welcomed_at
                ) VALUES (?, 'legacy-password-hash', ?, ?, ?, ?, ?,
                          CASE WHEN ? THEN CURRENT_TIMESTAMP END)
                """,
                (
                    username,
                    email,
                    google_sub,
                    "google" if google_sub else "legacy",
                    int(is_admin),
                    int(is_active),
                    int(welcomed),
                ),
            )
            database.commit()
            return cursor.lastrowid

    def login_user(self, user_id):
        with self.client.session_transaction() as session:
            session["user_id"] = user_id

    def google_claims(self, **overrides):
        claims = {
            "sub": "google-subject-123",
            "email": "alice@example.com",
            "email_verified": True,
            "name": "Alice Example",
            "picture": "https://example.com/alice.png",
        }
        claims.update(overrides)
        return claims

    def google_callback(self, claims=None):
        with self.client.session_transaction() as session:
            session["google_oidc_nonce"] = "test-nonce"
        with patch.object(
            self.google_oauth,
            "authorize_access_token",
            return_value={"userinfo": claims or self.google_claims()},
        ):
            return self.client.get("/auth/google/callback")

    def add_repository(self, user_id, document_root):
        repository_root = document_root.parent
        with self.app.app_context():
            database = get_db()
            cursor = database.execute(
                """
                INSERT INTO repositories (user_id, name, url, local_path, status)
                VALUES (?, 'demo', 'https://example.com/demo.git', ?, 'ready')
                """,
                (user_id, str(repository_root)),
            )
            database.commit()
            return cursor.lastrowid

    def add_site(
        self,
        user_id,
        repository_id,
        document_root,
        *,
        port=43100,
        status="stopped",
        runtime_backend=None,
    ):
        config = build_site_config(
            "Demo",
            document_root,
            "index.html",
            port,
            True,
            "demo.webmanager.example",
            43099,
        )
        with self.app.app_context():
            database = get_db()
            repository = database.execute(
                "SELECT local_path FROM repositories WHERE id = ?",
                (repository_id,),
            ).fetchone()
            domain_id = database.execute(
                "SELECT id FROM domains WHERE is_default = 1 LIMIT 1"
            ).fetchone()["id"]
            repository_root = Path(repository["local_path"]).resolve()
            resolved_document_root = Path(document_root).resolve()
            try:
                relative_folder = resolved_document_root.relative_to(repository_root)
            except ValueError:
                folder = "."
            else:
                folder = "." if relative_folder == Path(".") else relative_folder.as_posix()
            cursor = database.execute(
                """
                INSERT INTO sites (
                    user_id, repository_id, domain_id, name, slug, folder, document_root,
                    index_file, port, spa_fallback, nginx_config, status,
                    runtime_backend
                ) VALUES (?, ?, ?, 'Demo', 'demo', ?, ?, 'index.html', ?, 1, ?, ?, ?)
                """,
                (
                    user_id,
                    repository_id,
                    domain_id,
                    folder,
                    str(document_root),
                    port,
                    config,
                    status,
                    runtime_backend,
                ),
            )
            database.commit()
            return cursor.lastrowid

    def test_login_page_uses_google_only(self):
        response = self.client.get("/auth/login")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Continue with Google", response.data)
        self.assertNotIn(b"Password", response.data)
        self.assertIn(b"favicon.svg", response.data)
        self.assertIn(b"logo-mark.svg", response.data)
        self.assertIn(b"app.css?v=", response.data)
        self.assertIn(b"app.js?v=", response.data)

    def test_versioned_static_assets_are_cache_safe(self):
        page = self.client.get("/auth/login")
        css_url = page.data.decode("utf-8").split('href="/static/app.css?v=', 1)[1]
        css_version = css_url.split('"', 1)[0]

        response = self.client.get(f"/static/app.css?v={css_version}")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["Cache-Control"],
            "public, max-age=31536000, immutable",
        )
        response.close()

    def test_google_login_starts_oidc_with_configured_callback(self):
        with patch.object(
            self.google_oauth,
            "authorize_redirect",
            return_value=redirect("https://accounts.google.com/o/oauth2/v2/auth"),
        ) as authorize:
            response = self.client.get("/auth/google?next=/sites/7")
        self.assertEqual(response.status_code, 302)
        self.assertIn("accounts.google.com", response.headers["Location"])
        self.assertEqual(
            authorize.call_args.args[0],
            "https://webmanager.example/auth/google/callback",
        )
        self.assertEqual(authorize.call_args.kwargs["prompt"], "select_account")
        self.assertTrue(authorize.call_args.kwargs["nonce"])

    def test_google_login_uses_approved_dashboard_alias_callback(self):
        with self.app.app_context():
            database = get_db()
            database.execute(
                "INSERT INTO dashboard_domains (name) VALUES ('control.example')"
            )
            database.commit()
        with patch.object(
            self.google_oauth,
            "authorize_redirect",
            return_value=redirect("https://accounts.google.com/o/oauth2/v2/auth"),
        ) as authorize:
            response = self.client.get(
                "/auth/google",
                base_url="https://control.example",
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            authorize.call_args.args[0],
            "https://control.example/auth/google/callback",
        )

    def test_google_login_rejects_external_return_url(self):
        with patch.object(
            self.google_oauth,
            "authorize_redirect",
            return_value=redirect("https://accounts.google.com/o/oauth2/v2/auth"),
        ):
            response = self.client.get("/auth/google?next=https://evil.example/steal")
        self.assertEqual(response.status_code, 302)
        with self.client.session_transaction() as session:
            self.assertIsNone(session.get("post_login_next"))

    def test_google_callback_creates_user_and_signs_in(self):
        response = self.google_callback()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/welcome")  # a new account sees the guide

        with self.app.app_context():
            user = get_db().execute("SELECT * FROM users").fetchone()
            self.assertEqual(user["google_sub"], "google-subject-123")
            self.assertEqual(user["email"], "alice@example.com")
            self.assertEqual(user["display_name"], "Alice Example")
            self.assertEqual(user["is_admin"], 1)
            user_id = user["id"]

        with self.client.session_transaction() as session:
            self.assertEqual(session["user_id"], user_id)

        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"<h1>Sites</h1>", response.data)
        self.assertIn(b"Alice Example", response.data)

    def test_health_endpoint_checks_database(self):
        response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        # Exactly this: the updater installed on servers today compares the
        # whole answer before installing, so more fields break every update.
        self.assertEqual(response.get_json(), {"status": "ok"})

    def test_security_headers_are_set(self):
        response = self.client.get("/auth/login")
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        # One policy, the strict one: everything the pages load comes from here.
        self.assertEqual(
            response.headers.get_all("Content-Security-Policy"),
            ["default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'self'; "
             "frame-ancestors 'none'; form-action 'self'"],
        )
        import inspect

        import webmanager
        self.assertEqual(inspect.getsource(webmanager).count('"Content-Security-Policy"'), 1)

    def test_invalid_csrf_uses_friendly_error_page(self):
        user_id = self.add_user("alice")
        self.login_user(user_id)
        response = self.client.post("/auth/logout")
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Invalid CSRF token", response.data)

    def test_registration_redirects_to_the_sign_up_page(self):
        response = self.client.get("/auth/register")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/auth/signup"))

    def test_google_callback_rejects_unverified_email(self):
        response = self.google_callback(self.google_claims(email_verified=False))
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            self.assertIsNone(get_db().execute("SELECT id FROM users").fetchone())

    def test_google_workspace_domain_allowlist_uses_hd_claim(self):
        self.app.config["GOOGLE_ALLOWED_DOMAINS"] = "example.com"
        denied = self.google_callback(self.google_claims(email="alice@example.com"))
        self.assertEqual(denied.status_code, 302)
        with self.app.app_context():
            self.assertIsNone(get_db().execute("SELECT id FROM users").fetchone())

        allowed = self.google_callback(
            self.google_claims(sub="allowed-subject", hd="example.com")
        )
        self.assertEqual(allowed.status_code, 302)
        with self.app.app_context():
            self.assertIsNotNone(get_db().execute("SELECT id FROM users").fetchone())

    def test_google_email_allowlist_permits_listed_account(self):
        self.app.config["GOOGLE_ALLOWED_EMAILS"] = "alice@example.com"
        response = self.google_callback()
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            self.assertIsNotNone(get_db().execute("SELECT id FROM users").fetchone())

    def test_google_login_fails_closed_without_credentials(self):
        self.app.config["GOOGLE_CLIENT_ID"] = ""
        response = self.client.get("/auth/google", follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"has not been configured", response.data)

    def test_google_callback_links_existing_user_by_preconfigured_email(self):
        user_id = self.add_user("legacy-user", email="alice@example.com")
        response = self.google_callback()
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            user = get_db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            self.assertEqual(user["google_sub"], "google-subject-123")
            self.assertEqual(user["auth_provider"], "google")

    def test_user_cannot_open_another_users_repository(self):
        alice_id = self.add_user("alice")
        bob_id = self.add_user("bob")
        repository_root = Path(self.temp_directory.name) / "other-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(alice_id, repository_root)

        self.login_user(bob_id)
        response = self.client.get(f"/repositories/{repository_id}/select")
        self.assertEqual(response.status_code, 404)

        with self.app.app_context():
            self.assertIsNotNone(get_db().execute("SELECT 1 FROM users WHERE id = ?", (bob_id,)).fetchone())

    def test_only_repository_owner_or_manager_can_approve_site_update(self):
        alice_id = self.add_user("alice")
        bob_id = self.add_user("bob")
        repository_root = Path(self.temp_directory.name) / "approval-owner-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(alice_id, repository_root)
        self.login_user(bob_id)

        with patch.object(
            self.app.extensions["repository_refresh_manager"],
            "apply_pending",
        ) as apply_pending:
            response = self.client.post(
                f"/repositories/{repository_id}/updates/approve",
                data={"_csrf_token": self.csrf()},
            )

        self.assertEqual(response.status_code, 404)
        apply_pending.assert_not_called()

    def test_non_admin_cannot_open_admin_console(self):
        user_id = self.add_user("alice")
        self.login_user(user_id)
        response = self.client.get("/admin/")
        self.assertEqual(response.status_code, 403)

    def test_admin_console_warns_when_google_access_is_unrestricted(self):
        admin_id = self.add_user("admin", is_admin=True)
        self.login_user(admin_id)

        response = self.client.get("/admin/", follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"No allowed Google accounts are listed", response.data)

    def test_admin_console_keeps_workspaces_separate(self):
        admin_id = self.add_user("admin", is_admin=True)
        user_id = self.add_user("operator")
        repository_root = Path(self.temp_directory.name) / "admin-sections-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        site_id = self.add_site(user_id, repository_id, repository_root)
        with self.app.app_context():
            database = get_db()
            group_id = database.execute(
                "INSERT INTO groups (name) VALUES ('Operators')"
            ).lastrowid
            pool_id = database.execute(
                "INSERT INTO pools (name) VALUES ('Production')"
            ).lastrowid
            database.commit()
        self.login_user(admin_id)

        # The overview page was removed; /admin/ opens the first workspace.
        overview = self.client.get("/admin/")
        self.assertEqual(overview.status_code, 302)
        self.assertIn("section=people", overview.headers["Location"])

        people = self.client.get("/admin/?section=people")
        self.assertIn(f"/admin/users/{user_id}".encode(), people.data)
        self.assertNotIn(b'action="/admin/groups"', people.data)

        groups = self.client.get("/admin/?section=teams")
        self.assertIn(f"/admin/groups/{group_id}".encode(), groups.data)
        self.assertNotIn(f"/admin/users/{user_id}".encode(), groups.data)

        pools = self.client.get("/admin/access?section=pools")
        self.assertIn(f"/admin/pools/{pool_id}".encode(), pools.data)
        self.assertNotIn(f"/admin/sites/{site_id}/access".encode(), pools.data)

        site_access = self.client.get("/admin/access?section=sites")
        self.assertIn(f"/admin/sites/{site_id}/access".encode(), site_access.data)
        self.assertNotIn(f"/admin/pools/{pool_id}".encode(), site_access.data)

    def test_super_admin_can_add_domain_and_assign_it_to_site(self):
        admin_id = self.add_user("admin", is_admin=True)
        owner_id = self.add_user("owner")
        repository_root = Path(self.temp_directory.name) / "domain-site-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(owner_id, repository_root)
        site_id = self.add_site(owner_id, repository_id, repository_root)
        self.login_user(admin_id)

        response = self.client.post(
            "/admin/domains",
            data={
                "_csrf_token": self.csrf(),
                "name": "school-sites.example",
                "is_default": "on",
            },
            follow_redirects=True,
        )
        self.assertIn(b"Domain school-sites.example added", response.data)
        self.assertIn(b"project.school-sites.example", response.data)
        self.assertNotIn(b"*.school-sites.example", response.data, "no wildcard is suggested")
        self.assertIn(b"http://localhost:8080", response.data)
        self.assertIn(b"Host a site at the domain root", response.data)
        self.assertIn(b"WEBMANAGER-LAN-IP:8080", response.data)
        self.assertIn(b"Always include <code>:8080</code>", response.data)

        with self.app.app_context():
            domain_id = get_db().execute(
                "SELECT id FROM domains WHERE name = 'school-sites.example'"
            ).fetchone()["id"]

        self.login_user(owner_id)
        with patch.object(
            self.app.extensions["runtime_manager"],
            "sync_nginx_configs",
        ):
            response = self.client.post(
                f"/sites/{site_id}/settings",
                data={
                    "_csrf_token": self.csrf(),
                    "name": "Demo",
                    "slug": "demo",
                    "folder": "domain-site-repo",
                    "port": "43100",
                    "domain_id": str(domain_id),
                    "spa_fallback": "on",
                },
                follow_redirects=True,
            )
        self.assertIn(b"Site settings saved", response.data)
        with self.app.app_context():
            site = get_db().execute(
                "SELECT * FROM sites WHERE id = ?",
                (site_id,),
            ).fetchone()
        self.assertEqual(site["domain_id"], domain_id)
        self.assertIn(
            "server_name demo.school-sites.example",
            site["nginx_config"],
        )

        self.login_user(admin_id)
        blocked = self.client.post(
            f"/admin/domains/{domain_id}/delete",
            data={"_csrf_token": self.csrf()},
            follow_redirects=True,
        )
        self.assertIn(b"Move the 1 assigned site", blocked.data)

    def test_delegated_admin_cannot_manage_domains(self):
        manager_id = self.add_user("manager")
        with self.app.app_context():
            database = get_db()
            group_id = database.execute(
                "INSERT INTO groups (name) VALUES ('Access managers')"
            ).lastrowid
            database.execute(
                """
                INSERT INTO group_permissions (group_id, permission_code)
                VALUES (?, 'access.manage')
                """,
                (group_id,),
            )
            database.execute(
                "INSERT INTO user_groups (user_id, group_id) VALUES (?, ?)",
                (manager_id, group_id),
            )
            database.commit()
        self.login_user(manager_id)

        self.assertEqual(self.client.get("/admin/domains").status_code, 403)
        response = self.client.post(
            "/admin/domains",
            data={"_csrf_token": self.csrf(), "name": "blocked.example"},
        )
        self.assertEqual(response.status_code, 403)
        response = self.client.post(
            "/admin/domains/dashboard",
            data={"_csrf_token": self.csrf(), "name": "control.example"},
        )
        self.assertEqual(response.status_code, 403)

    def test_super_admin_can_reset_default_domain_persistently(self):
        admin_id = self.add_user("admin", is_admin=True)
        self.login_user(admin_id)

        page = self.client.get("/admin/domains")
        self.assertIn(b"Reset default", page.data)

        response = self.client.post(
            "/admin/domains/default/reset",
            data={"_csrf_token": self.csrf()},
            follow_redirects=True,
        )
        self.assertIn(b"Default deployment domain cleared", response.data)
        self.assertIn(b"No default deployment domain is set", response.data)

        with self.app.app_context():
            database = get_db()
            self.assertIsNone(
                database.execute(
                    "SELECT id FROM domains WHERE is_default = 1"
                ).fetchone()
            )
            self.assertIsNone(default_domain(database))
            db.init_db()
            self.assertIsNone(
                database.execute(
                    "SELECT id FROM domains WHERE is_default = 1"
                ).fetchone()
            )

        self.client.post(
            "/admin/domains",
            data={
                "_csrf_token": self.csrf(),
                "name": "another.example",
            },
        )
        with self.app.app_context():
            self.assertIsNone(
                get_db().execute(
                    "SELECT id FROM domains WHERE is_default = 1"
                ).fetchone()
            )

    def test_non_admin_cannot_reset_default_domain(self):
        user_id = self.add_user("member")
        self.login_user(user_id)

        response = self.client.post(
            "/admin/domains/default/reset",
            data={"_csrf_token": self.csrf()},
        )
        self.assertEqual(response.status_code, 403)

    def test_super_admin_can_manage_multiple_dashboard_domains(self):
        admin_id = self.add_user("admin", is_admin=True)
        self.login_user(admin_id)
        runtime = self.app.extensions["runtime_manager"]

        with patch.object(runtime, "apply_nginx_configs"):
            response = self.client.post(
                "/admin/domains/dashboard",
                data={
                    "_csrf_token": self.csrf(),
                    "name": "control.example",
                },
                follow_redirects=True,
            )
        self.assertIn(b"Dashboard domain control.example added", response.data)
        self.assertIn(
            b"https://control.example/auth/google/callback",
            response.data,
        )

        with self.app.app_context():
            database = get_db()
            alias = database.execute(
                "SELECT * FROM dashboard_domains WHERE name = 'control.example'"
            ).fetchone()
            original = database.execute(
                "SELECT * FROM dashboard_domains WHERE name = 'webmanager.example'"
            ).fetchone()
        self.assertEqual(alias["is_primary"], 0)

        with patch.object(runtime, "apply_nginx_configs"):
            response = self.client.post(
                f"/admin/domains/dashboard/{alias['id']}/primary",
                data={"_csrf_token": self.csrf()},
                follow_redirects=True,
            )
        self.assertIn(b"primary dashboard domain", response.data)

        refused = self.client.post(
            f"/admin/domains/dashboard/{alias['id']}/delete",
            data={"_csrf_token": self.csrf()},
            follow_redirects=True,
        )
        self.assertIn(b"Make another dashboard domain primary", refused.data)

        with patch.object(runtime, "apply_nginx_configs"):
            self.client.post(
                f"/admin/domains/dashboard/{original['id']}/primary",
                data={"_csrf_token": self.csrf()},
            )
            deleted = self.client.post(
                f"/admin/domains/dashboard/{alias['id']}/delete",
                data={"_csrf_token": self.csrf()},
                follow_redirects=True,
            )
        self.assertIn(b"Dashboard domain control.example removed", deleted.data)

    def test_dashboard_domain_can_also_be_a_deployment_domain(self):
        admin_id = self.add_user("admin", is_admin=True)
        self.login_user(admin_id)
        runtime = self.app.extensions["runtime_manager"]
        with patch.object(runtime, "apply_nginx_configs"):
            self.client.post(
                "/admin/domains/dashboard",
                data={
                    "_csrf_token": self.csrf(),
                    "name": "shared.example",
                },
            )
        response = self.client.post(
            "/admin/domains",
            data={
                "_csrf_token": self.csrf(),
                "name": "shared.example",
            },
            follow_redirects=True,
        )
        self.assertIn(b"Domain shared.example added", response.data)
        self.assertIn(b"Dashboard address reserved", response.data)
        with self.app.app_context():
            domain = get_db().execute(
                "SELECT * FROM domains WHERE name = 'shared.example'"
            ).fetchone()
        self.assertIsNotNone(domain)

    def test_deployment_domain_can_also_be_added_as_dashboard_domain(self):
        admin_id = self.add_user("admin", is_admin=True)
        self.login_user(admin_id)
        with self.app.app_context():
            database = get_db()
            database.execute(
                "INSERT INTO domains (name) VALUES ('shared.example')"
            )
            database.commit()
        runtime = self.app.extensions["runtime_manager"]

        with patch.object(runtime, "apply_nginx_configs"):
            response = self.client.post(
                "/admin/domains/dashboard",
                data={
                    "_csrf_token": self.csrf(),
                    "name": "shared.example",
                },
                follow_redirects=True,
            )

        self.assertIn(b"Dashboard domain shared.example added", response.data)
        with self.app.app_context():
            dashboard_domain = get_db().execute(
                """
                SELECT * FROM dashboard_domains
                WHERE name = 'shared.example'
                """
            ).fetchone()
        self.assertIsNotNone(dashboard_domain)

    def test_domain_blocklist_blocks_parent_and_subdomains(self):
        admin_id = self.add_user("admin", is_admin=True)
        owner_id = self.add_user("owner")
        repository_root = Path(self.temp_directory.name) / "blocked-domain-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(owner_id, repository_root)
        site_id = self.add_site(owner_id, repository_id, repository_root)
        self.login_user(admin_id)

        response = self.client.post(
            "/admin/domains/blocklist",
            data={
                "_csrf_token": self.csrf(),
                "blocked_domains": "webmanager.example\ninternal.test",
            },
            follow_redirects=True,
        )
        self.assertIn(b"Domain blocklist saved with 2 entries", response.data)
        self.assertIn(b"Blocked", response.data)
        self.assertIn(b"Existing sites remain online until moved", response.data)

        refused = self.client.post(
            "/admin/domains",
            data={
                "_csrf_token": self.csrf(),
                "name": "school.webmanager.example",
            },
            follow_redirects=True,
        )
        self.assertIn(b"blocked by the deployment-domain blocklist", refused.data)
        with self.app.app_context():
            self.assertIsNone(
                get_db().execute(
                    "SELECT id FROM domains WHERE name = 'school.webmanager.example'"
                ).fetchone()
            )
            site = get_db().execute(
                "SELECT * FROM sites WHERE id = ?",
                (site_id,),
            ).fetchone()
        self.assertIn("server_name demo.webmanager.example", site["nginx_config"])

        self.login_user(owner_id)
        settings = self.client.get(f"/sites/{site_id}/settings")
        self.assertIn(b"blocked; move recommended", settings.data)
        refused_change = self.client.post(
            f"/sites/{site_id}/settings",
            data={
                "_csrf_token": self.csrf(),
                "name": "Demo",
                "slug": "demo-new",
                "folder": "blocked-domain-repo",
                "port": "43100",
                "domain_id": str(site["domain_id"]),
                "spa_fallback": "on",
            },
            follow_redirects=True,
        )
        self.assertIn(
            b"Keep the existing public hostname or move the site",
            refused_change.data,
        )
        with self.app.app_context():
            unchanged = get_db().execute(
                "SELECT slug, use_domain_root FROM sites WHERE id = ?",
                (site_id,),
            ).fetchone()
        self.assertEqual(unchanged["slug"], "demo")
        self.assertEqual(unchanged["use_domain_root"], 0)

    def test_deleting_default_domain_does_not_promote_blocked_domain(self):
        admin_id = self.add_user("admin", is_admin=True)
        self.login_user(admin_id)

        self.client.post(
            "/admin/domains",
            data={
                "_csrf_token": self.csrf(),
                "name": "blocked.example",
            },
        )
        self.client.post(
            "/admin/domains",
            data={
                "_csrf_token": self.csrf(),
                "name": "replacement.example",
                "is_default": "on",
            },
        )
        self.client.post(
            "/admin/domains/blocklist",
            data={
                "_csrf_token": self.csrf(),
                "blocked_domains": "blocked.example",
            },
        )
        with self.app.app_context():
            database = get_db()
            replacement_id = database.execute(
                "SELECT id FROM domains WHERE name = 'replacement.example'"
            ).fetchone()["id"]

        self.client.post(
            f"/admin/domains/{replacement_id}/delete",
            data={"_csrf_token": self.csrf()},
        )

        with self.app.app_context():
            default = get_db().execute(
                "SELECT name FROM domains WHERE is_default = 1"
            ).fetchone()
        self.assertIsNotNone(default)
        self.assertNotEqual(default["name"], "blocked.example")

    def test_admin_can_create_group_and_assign_it_to_user(self):
        admin_id = self.add_user("admin", is_admin=True)
        user_id = self.add_user("operator")
        self.login_user(admin_id)

        response = self.client.post(
            "/admin/groups",
            data={
                "_csrf_token": self.csrf(),
                "name": "Operators",
                "description": "Deployment operators",
                "permissions": ["resources.view_all", "resources.manage_all"],
            },
            follow_redirects=True,
        )
        self.assertIn(b"Team Operators created", response.data)
        with self.app.app_context():
            group = get_db().execute(
                "SELECT * FROM groups WHERE name = 'Operators'"
            ).fetchone()

        response = self.client.post(
            f"/admin/users/{user_id}",
            data={
                "_csrf_token": self.csrf(),
                "is_active": "on",
                "groups": [str(group["id"])],
            },
            follow_redirects=True,
        )
        self.assertIn(b"Updated operator", response.data)
        with self.app.app_context():
            permissions = {
                row["permission_code"]
                for row in get_db().execute(
                    """
                    SELECT group_permissions.permission_code
                    FROM user_groups
                    JOIN group_permissions
                      ON group_permissions.group_id = user_groups.group_id
                    WHERE user_groups.user_id = ?
                    """,
                    (user_id,),
                ).fetchall()
            }
        self.assertEqual(
            permissions,
            {"resources.view_all", "resources.manage_all"},
        )

    def test_admin_can_create_team_from_simple_permission_profile(self):
        admin_id = self.add_user("admin", is_admin=True)
        self.login_user(admin_id)

        response = self.client.post(
            "/admin/groups",
            data={
                "_csrf_token": self.csrf(),
                "name": "Site managers",
                "permission_profile": "operator",
            },
            follow_redirects=True,
        )

        self.assertIn(b"Team Site managers created", response.data)
        self.assertIn(b"All-site manager", response.data)
        with self.app.app_context():
            permissions = {
                row["permission_code"]
                for row in get_db().execute(
                    """
                    SELECT group_permissions.permission_code
                    FROM groups
                    JOIN group_permissions
                      ON group_permissions.group_id = groups.id
                    WHERE groups.name = 'Site managers'
                    """
                ).fetchall()
            }
        self.assertEqual(
            permissions,
            {"resources.view_all", "resources.manage_all"},
        )

    def test_dashboard_separates_sites_from_git_sources(self):
        owner_id = self.add_user("owner")
        repository_root = Path(self.temp_directory.name) / "source-view-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        self.add_repository(owner_id, repository_root)
        self.login_user(owner_id)

        sites = self.client.get("/?view=sites")
        self.assertIn(b"<h1>Sites</h1>", sites.data)
        self.assertNotIn(b"Install automatically", sites.data)

        sources = self.client.get("/?view=sources")
        self.assertIn(b"Git sources", sources.data)
        self.assertIn(b"Add a source", sources.data)
        self.assertIn(b"Install automatically", sources.data)

    def test_dashboard_explains_every_site_needing_attention(self):
        owner_id = self.add_user("owner")
        repository_root = Path(self.temp_directory.name) / "attention-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(owner_id, repository_root)
        self.add_site(owner_id, repository_id, repository_root)
        self.login_user(owner_id)

        healthy = self.client.get("/")
        self.assertIn(b"data-attention-count>0<", healthy.data)

        with self.app.app_context():
            database = get_db()
            database.execute(
                """
                UPDATE repositories
                SET update_state = 'failed',
                    update_error = 'Repository authentication failed'
                WHERE id = ?
                """,
                (repository_id,),
            )
            database.commit()

        failed = self.client.get("/")
        self.assertIn(b"data-attention-count>1<", failed.data)
        self.assertIn(b"Source update check failed", failed.data)
        self.assertIn(b"Repository authentication failed", failed.data)

    def test_view_all_permission_is_read_only_for_other_users_resources(self):
        owner_id = self.add_user("owner")
        viewer_id = self.add_user("viewer")
        repository_root = Path(self.temp_directory.name) / "shared-view-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(owner_id, repository_root)
        site_id = self.add_site(owner_id, repository_id, repository_root)
        with self.app.app_context():
            database = get_db()
            group = database.execute(
                "INSERT INTO groups (name) VALUES ('Auditors')"
            )
            database.execute(
                """
                INSERT INTO group_permissions (group_id, permission_code)
                VALUES (?, 'resources.view_all')
                """,
                (group.lastrowid,),
            )
            database.execute(
                "INSERT INTO user_groups (user_id, group_id) VALUES (?, ?)",
                (viewer_id, group.lastrowid),
            )
            database.commit()
        self.login_user(viewer_id)

        dashboard = self.client.get("/")
        self.assertIn(b">Owner<", dashboard.data)
        self.assertIn(b"Read only", dashboard.data)
        self.assertEqual(self.client.get(f"/sites/{site_id}").status_code, 200)
        denied = self.client.post(
            f"/sites/{site_id}/start",
            data={"_csrf_token": self.csrf()},
        )
        self.assertEqual(denied.status_code, 404)

    def test_manage_all_permission_can_control_other_users_site(self):
        owner_id = self.add_user("owner")
        operator_id = self.add_user("operator")
        repository_root = Path(self.temp_directory.name) / "managed-site-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(owner_id, repository_root)
        site_id = self.add_site(owner_id, repository_id, repository_root)
        with self.app.app_context():
            database = get_db()
            group = database.execute(
                "INSERT INTO groups (name) VALUES ('Global operators')"
            )
            database.execute(
                """
                INSERT INTO group_permissions (group_id, permission_code)
                VALUES (?, 'resources.manage_all')
                """,
                (group.lastrowid,),
            )
            database.execute(
                "INSERT INTO user_groups (user_id, group_id) VALUES (?, ?)",
                (operator_id, group.lastrowid),
            )
            database.commit()
        self.login_user(operator_id)

        with patch.object(
            self.app.extensions["runtime_manager"],
            "start_site",
            return_value="nginx",
        ):
            response = self.client.post(
                f"/sites/{site_id}/start",
                data={"_csrf_token": self.csrf()},
            )
        self.assertEqual(response.status_code, 303)

    def test_direct_site_viewer_can_see_but_not_control_site(self):
        owner_id = self.add_user("owner")
        viewer_id = self.add_user("viewer")
        repository_root = Path(self.temp_directory.name) / "direct-view-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(owner_id, repository_root)
        site_id = self.add_site(owner_id, repository_id, repository_root)
        with self.app.app_context():
            database = get_db()
            database.execute(
                """
                INSERT INTO site_acl (site_id, user_id, role)
                VALUES (?, ?, 'viewer')
                """,
                (site_id, viewer_id),
            )
            database.commit()
        self.login_user(viewer_id)

        dashboard = self.client.get("/")
        self.assertIn(b"Demo", dashboard.data)
        self.assertIn(b">View</a>", dashboard.data)
        self.assertEqual(self.client.get(f"/sites/{site_id}").status_code, 200)
        denied = self.client.post(
            f"/sites/{site_id}/start",
            data={"_csrf_token": self.csrf()},
        )
        self.assertEqual(denied.status_code, 404)
        self.assertEqual(
            self.client.get(f"/repositories/{repository_id}/select").status_code,
            404,
        )

    def test_pool_group_operator_can_control_only_pooled_site(self):
        owner_id = self.add_user("owner")
        operator_id = self.add_user("operator")
        repository_root = Path(self.temp_directory.name) / "pool-operator-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(owner_id, repository_root)
        site_id = self.add_site(owner_id, repository_id, repository_root)
        with self.app.app_context():
            database = get_db()
            group_id = database.execute(
                "INSERT INTO groups (name) VALUES ('Web operators')"
            ).lastrowid
            pool_id = database.execute(
                "INSERT INTO pools (name) VALUES ('Production')"
            ).lastrowid
            database.execute(
                "INSERT INTO user_groups (user_id, group_id) VALUES (?, ?)",
                (operator_id, group_id),
            )
            database.execute(
                "INSERT INTO pool_sites (pool_id, site_id) VALUES (?, ?)",
                (pool_id, site_id),
            )
            database.execute(
                """
                INSERT INTO pool_acl (pool_id, group_id, role)
                VALUES (?, ?, 'operator')
                """,
                (pool_id, group_id),
            )
            database.commit()
        self.login_user(operator_id)

        dashboard = self.client.get("/")
        self.assertIn(b"Production", dashboard.data)
        self.assertIn(b">Manage</a>", dashboard.data)
        with patch.object(
            self.app.extensions["runtime_manager"],
            "start_site",
            return_value="nginx",
        ):
            response = self.client.post(
                f"/sites/{site_id}/start",
                data={"_csrf_token": self.csrf()},
            )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            self.client.get(f"/repositories/{repository_id}/select").status_code,
            404,
        )

    def test_admin_can_assign_pool_access_and_delete_pool_without_site(self):
        admin_id = self.add_user("admin", is_admin=True)
        owner_id = self.add_user("owner")
        viewer_id = self.add_user("viewer")
        repository_root = Path(self.temp_directory.name) / "admin-pool-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(owner_id, repository_root)
        site_id = self.add_site(owner_id, repository_id, repository_root)
        self.login_user(admin_id)

        access_page = self.client.get("/admin/access")
        self.assertEqual(access_page.status_code, 200)
        self.assertIn(b"People &amp; access", access_page.data)
        self.assertIn(b"Site exceptions", access_page.data)

        response = self.client.post(
            "/admin/pools",
            data={
                "_csrf_token": self.csrf(),
                "name": "Customer sites",
                "description": "Delegated customer deployments",
            },
        )
        self.assertEqual(response.status_code, 303)
        with self.app.app_context():
            pool_id = get_db().execute(
                "SELECT id FROM pools WHERE name = 'Customer sites'"
            ).fetchone()["id"]

        response = self.client.post(
            f"/admin/pools/{pool_id}",
            data={
                "_csrf_token": self.csrf(),
                "name": "Customer sites",
                "sites": [str(site_id)],
                f"user_role_{viewer_id}": "viewer",
            },
        )
        self.assertEqual(response.status_code, 303)
        self.login_user(viewer_id)
        self.assertEqual(self.client.get(f"/sites/{site_id}").status_code, 200)

        self.login_user(admin_id)
        response = self.client.post(
            f"/admin/pools/{pool_id}/delete",
            data={"_csrf_token": self.csrf()},
        )
        self.assertEqual(response.status_code, 303)
        with self.app.app_context():
            self.assertIsNotNone(
                get_db().execute(
                    "SELECT id FROM sites WHERE id = ?", (site_id,)
                ).fetchone()
            )
        self.login_user(viewer_id)
        self.assertEqual(self.client.get(f"/sites/{site_id}").status_code, 404)

    def test_final_active_admin_cannot_be_demoted(self):
        admin_id = self.add_user("admin", is_admin=True)
        self.login_user(admin_id)
        response = self.client.post(
            f"/admin/users/{admin_id}",
            data={
                "_csrf_token": self.csrf(),
                "is_active": "on",
            },
            follow_redirects=True,
        )
        self.assertIn(b"final active administrator", response.data)
        with self.app.app_context():
            admin = get_db().execute(
                "SELECT * FROM users WHERE id = ?",
                (admin_id,),
            ).fetchone()
            self.assertEqual(admin["is_admin"], 1)

    def test_delegated_user_manager_cannot_grant_permissions_they_lack(self):
        manager_id = self.add_user("manager")
        target_id = self.add_user("target")
        with self.app.app_context():
            database = get_db()
            user_managers = database.execute(
                "INSERT INTO groups (name) VALUES ('User managers')"
            ).lastrowid
            operators = database.execute(
                "INSERT INTO groups (name) VALUES ('Operators')"
            ).lastrowid
            database.execute(
                """
                INSERT INTO group_permissions (group_id, permission_code)
                VALUES (?, 'users.manage')
                """,
                (user_managers,),
            )
            database.execute(
                """
                INSERT INTO group_permissions (group_id, permission_code)
                VALUES (?, 'resources.manage_all')
                """,
                (operators,),
            )
            database.execute(
                "INSERT INTO user_groups (user_id, group_id) VALUES (?, ?)",
                (manager_id, user_managers),
            )
            database.commit()
        self.login_user(manager_id)

        response = self.client.post(
            f"/admin/users/{target_id}",
            data={
                "_csrf_token": self.csrf(),
                "is_active": "on",
                "groups": [str(operators)],
            },
        )
        self.assertEqual(response.status_code, 403)
        with self.app.app_context():
            membership = get_db().execute(
                "SELECT 1 FROM user_groups WHERE user_id = ? AND group_id = ?",
                (target_id, operators),
            ).fetchone()
            self.assertIsNone(membership)

    def test_only_super_admin_can_approve_exact_program_update(self):
        commit = "a" * 40
        status_path = Path(self.app.config["PROGRAM_UPDATE_STATUS_FILE"])
        status_path.write_text(
            json.dumps(
                {
                    "state": "available",
                    "installed_commit": "b" * 40,
                    "available_commit": commit,
                    "update_available": True,
                    "message": "Update available.",
                    "checked_at": "2026-06-11 12:00:00 UTC",
                }
            ),
            encoding="utf-8",
        )

        user_id = self.add_user("manager")
        self.login_user(user_id)
        denied = self.client.post(
            "/admin/updates/install",
            data={"_csrf_token": self.csrf(), "commit": commit},
        )
        self.assertEqual(denied.status_code, 403)

        admin_id = self.add_user("admin", is_admin=True)
        self.login_user(admin_id)
        response = self.client.post(
            "/admin/updates/install",
            data={"_csrf_token": self.csrf(), "commit": commit},
            follow_redirects=True,
        )
        self.assertIn(b"Update approved", response.data)
        request_path = Path(self.app.config["PROGRAM_UPDATE_REQUEST_FILE"])
        self.assertEqual(request_path.read_text(encoding="ascii").strip(), commit)

    def test_only_super_admin_can_request_program_update_check(self):
        user_id = self.add_user("alice")
        self.login_user(user_id)
        response = self.client.post(
            "/admin/updates/check",
            data={"_csrf_token": self.csrf()},
        )
        self.assertEqual(response.status_code, 403)

        admin_id = self.add_user("admin", is_admin=True)
        self.login_user(admin_id)
        response = self.client.post(
            "/admin/updates/check",
            data={"_csrf_token": self.csrf()},
            follow_redirects=True,
        )
        self.assertIn(b"Update check requested", response.data)
        check_path = Path(
            self.app.config["PROGRAM_UPDATE_CHECK_REQUEST_FILE"]
        )
        self.assertEqual(check_path.read_text(encoding="ascii").strip(), "check")

    def test_program_update_approval_rejects_stale_commit(self):
        available = "c" * 40
        Path(self.app.config["PROGRAM_UPDATE_STATUS_FILE"]).write_text(
            json.dumps(
                {
                    "state": "available",
                    "installed_commit": "b" * 40,
                    "available_commit": available,
                    "update_available": True,
                }
            ),
            encoding="utf-8",
        )
        admin_id = self.add_user("admin", is_admin=True)
        self.login_user(admin_id)

        response = self.client.post(
            "/admin/updates/install",
            data={"_csrf_token": self.csrf(), "commit": "d" * 40},
            follow_redirects=True,
        )

        self.assertIn(b"no longer available", response.data)
        self.assertFalse(
            Path(self.app.config["PROGRAM_UPDATE_REQUEST_FILE"]).exists()
        )

    def test_ago_filter_handles_updater_timestamp_with_and_without_utc_suffix(self):
        # deploy/debian/update.sh used to write "YYYY-MM-DD HH:MM:SS UTC",
        # which datetime.fromisoformat() can't parse; that silently made
        # every check look stale and printed the raw timestamp instead of a
        # relative time. Both the current (no suffix) and legacy (" UTC")
        # formats must render as relative text.
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        ago = self.app.jinja_env.filters["ago"]
        self.assertEqual(ago(now), "just now")
        self.assertEqual(ago(f"{now} UTC"), "just now")

    def test_auto_request_program_check_respects_a_recent_check(self):
        from webmanager.admin import _auto_request_program_check

        with self.app.test_request_context():
            recent = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            self.assertFalse(
                _auto_request_program_check({"state": "current", "checked_at": recent})
            )
            self.assertFalse(
                Path(self.app.config["PROGRAM_UPDATE_CHECK_REQUEST_FILE"]).exists()
            )

            self.assertTrue(
                _auto_request_program_check(
                    {"state": "current", "checked_at": "2020-01-01 00:00:00"}
                )
            )
            self.assertTrue(
                Path(self.app.config["PROGRAM_UPDATE_CHECK_REQUEST_FILE"]).exists()
            )

    def test_live_update_check_reports_real_github_state(self):
        import subprocess
        from unittest import mock
        from webmanager import update_status

        self.addCleanup(setattr, update_status, "_live_status", None)
        repo = "https://github.com/example/webmanager.git"
        installed = "a" * 40
        latest = "b" * 40

        def fake(stdout="", stderr="", code=0):
            return subprocess.CompletedProcess([], code, stdout, stderr)

        with mock.patch("subprocess.run") as run:
            run.return_value = fake(f"{latest}\trefs/heads/main\n")
            result = update_status.check_upstream(repo, "main", installed)
            self.assertEqual(result["state"], "available")
            self.assertTrue(result["update_available"])
            self.assertEqual(result["available_commit"], latest)

            run.return_value = fake(f"{installed}\trefs/heads/main\n")
            self.assertEqual(
                update_status.check_upstream(repo, "main", installed)["state"],
                "current",
            )

            run.return_value = fake("", "fatal: unable to access", 128)
            result = update_status.check_upstream(repo, "main", installed)
            self.assertEqual(result["state"], "error")
            self.assertIn("Could not reach GitHub", result["message"])

            run.return_value = fake("")
            self.assertIn(
                "not found",
                update_status.check_upstream(repo, "nope", installed)["message"],
            )

        with mock.patch("subprocess.run") as run:
            run.return_value = fake(f"{latest}\trefs/heads/main\n")
            unknown = update_status.check_upstream(repo, "main", None)
            self.assertEqual(unknown["state"], "available")
            self.assertTrue(unknown["update_available"])
            self.assertIn("couldn't be identified", unknown["message"])
            # A recorded abbreviated commit still counts as the same version.
            self.assertEqual(
                update_status.check_upstream(repo, "main", latest[:12])["state"], "current"
            )

        bad = update_status.check_upstream("https://evil.example/x.git", "main", installed)
        self.assertEqual(bad["state"], "error")

    def test_check_now_runs_a_live_check_and_reports_the_result(self):
        import subprocess
        from unittest import mock

        from webmanager import update_status

        self.addCleanup(setattr, update_status, "_live_status", None)
        self.app.config["LIVE_UPDATE_CHECK"] = True
        self.app.config["UPDATER_ACTIVE"] = False
        user_id = self.add_user("root-admin", is_admin=True)
        self.login_user(user_id)
        latest = "c" * 40
        completed = subprocess.CompletedProcess(
            [], 0, f"{latest}\trefs/heads/main\n", ""
        )
        with mock.patch("subprocess.run", return_value=completed), mock.patch(
            "webmanager.update_status.installed_commit", return_value="a" * 40
        ):
            response = self.client.post(
                "/admin/updates/check",
                data={"_csrf_token": self.csrf()},
                follow_redirects=True,
            )
        self.assertIn(b"new version is available", response.data)
        self.assertIn(latest[:12].encode(), response.data)
        self.assertIn(b"systemctl enable --now webmanager-update.path", response.data)

    def test_install_button_is_disabled_while_the_updater_is_off(self):
        Path(self.app.config["PROGRAM_UPDATE_STATUS_FILE"]).write_text(
            json.dumps(
                {
                    "state": "available",
                    "installed_commit": "b" * 40,
                    "available_commit": "a" * 40,
                    "update_available": True,
                    "message": "Update available.",
                    "checked_at": "2026-06-11 12:00:00",
                }
            ),
            encoding="utf-8",
        )
        self.login_user(self.add_user("root-admin", is_admin=True))

        self.app.config["UPDATER_ACTIVE"] = False
        off = self.client.get("/admin/?section=updates").data.decode("utf-8")
        self.assertRegex(off, r'<button class="btn btn-primary" type="submit" disabled[^>]*>')
        self.assertIn("Approve and install", off)

        self.app.config["UPDATER_ACTIVE"] = True
        on = self.client.get("/admin/?section=updates").data.decode("utf-8")
        self.assertNotRegex(on, r'<button class="btn btn-primary" type="submit" disabled')
        self.assertIn("Approve and install", on)

    def test_install_is_refused_when_the_updater_is_off(self):
        self.app.config["UPDATER_ACTIVE"] = False
        user_id = self.add_user("root-admin", is_admin=True)
        self.login_user(user_id)
        response = self.client.post(
            "/admin/updates/install",
            data={"_csrf_token": self.csrf(), "commit": "d" * 40},
            follow_redirects=True,
        )
        self.assertIn(b"webmanager-update.path", response.data)
        self.assertFalse(
            Path(self.app.config["PROGRAM_UPDATE_REQUEST_FILE"]).exists()
        )

    def test_disabled_user_session_is_rejected(self):
        user_id = self.add_user("disabled", is_active=False)
        self.login_user(user_id)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/auth/login", response.headers["Location"])

    def test_deploy_generates_unique_port_and_owned_site(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "repo"
        site_root = repository_root / "public"
        site_root.mkdir(parents=True)
        (site_root / "index.html").write_text("<h1>Hello</h1>", encoding="utf-8")
        repository_id = self.add_repository(user_id, site_root)
        self.login_user(user_id)

        with patch("webmanager.services.RuntimeManager.start_site", return_value="builtin"):
            response = self.client.post(
                f"/repositories/{repository_id}/deploy",
                data={
                    "_csrf_token": self.csrf(),
                    "site_name": "Demo Site",
                    "folder": "public",
                    "spa_fallback": "on",
                },
            )

        self.assertEqual(response.status_code, 303)
        with self.app.app_context():
            site = get_db().execute("SELECT * FROM sites").fetchone()
            self.assertEqual(site["user_id"], user_id)
            self.assertEqual(site["document_root"], str(site_root.resolve()))
            self.assertTrue(config_uses_port(site["nginx_config"], site["port"]))
            self.assertTrue(config_uses_port(site["nginx_config"], 43099))
            self.assertIn(
                "server_name demo-site.webmanager.example",
                site["nginx_config"],
            )
            self.assertIn("try_files $uri $uri/ /index.html", site["nginx_config"])
            get_db().execute(
                "UPDATE sites SET status = 'running' WHERE id = ?",
                (site["id"],),
            )
            get_db().commit()

        response = self.client.get("/")
        self.assertIn(b"https://demo-site.webmanager.example", response.data)
        self.assertIn(
            b'href="https://demo-site.webmanager.example" target="_blank" rel="noopener noreferrer"',
            response.data,
        )
        response = self.client.get(f"/sites/{site['id']}")
        self.assertIn(b'href="https://demo-site.webmanager.example"', response.data)
        self.assertIn(b"<span>demo-site.webmanager.example</span><div>Exact hostname", response.data)
        self.assertNotIn(b"*.webmanager.example", response.data, "no wildcard is suggested")
        self.assertIn(b"http://localhost:8080", response.data)
        self.assertIn(
            b"curl -I -H &#39;Host: demo-site.webmanager.example&#39;",
            response.data,
        )
        self.assertIn(
            b'href="https://demo-site.webmanager.example" target="_blank" rel="noopener noreferrer"',
            response.data,
        )

    def test_multiple_site_folders_can_be_deployed_together(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "multi-site-repo"
        for folder in ("docs", "status"):
            site_root = repository_root / folder
            site_root.mkdir(parents=True)
            (site_root / "index.html").write_text(folder, encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root / "docs")
        self.login_user(user_id)

        with patch("webmanager.services.RuntimeManager.start_site", return_value="nginx"):
            response = self.client.post(
                f"/repositories/{repository_id}/deploy",
                data={
                    "_csrf_token": self.csrf(),
                    "multi_deploy": "1",
                    "selected": ["0", "1"],
                    "folder_0": "docs",
                    "site_name_0": "Documentation",
                    "spa_fallback_0": "on",
                    "folder_1": "status",
                    "site_name_1": "Status",
                },
                follow_redirects=True,
            )

        self.assertIn(b"Deployed 2 sites", response.data)
        with self.app.app_context():
            sites = get_db().execute(
                "SELECT name, folder, port FROM sites ORDER BY name"
            ).fetchall()
        self.assertEqual(
            [(site["name"], site["folder"]) for site in sites],
            [("Documentation", "docs"), ("Status", "status")],
        )
        self.assertNotEqual(sites[0]["port"], sites[1]["port"])

    def test_site_can_be_deployed_at_domain_root(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "root-domain-repo"
        site_root = repository_root / "public"
        site_root.mkdir(parents=True)
        (site_root / "index.html").write_text("root", encoding="utf-8")
        repository_id = self.add_repository(user_id, site_root)
        with self.app.app_context():
            database = get_db()
            domain_id = database.execute(
                "INSERT INTO domains (name) VALUES ('example.com')"
            ).lastrowid
            database.commit()
        self.login_user(user_id)

        selection = self.client.get(
            f"/repositories/{repository_id}/select"
        )
        self.assertIn(b"Use the bare domain", selection.data)
        self.assertIn(b'name="use_domain_root"', selection.data)

        with patch("webmanager.services.RuntimeManager.start_site", return_value="nginx"):
            response = self.client.post(
                f"/repositories/{repository_id}/deploy",
                data={
                    "_csrf_token": self.csrf(),
                    "multi_deploy": "1",
                    "selected": "0",
                    "folder_0": "public",
                    "site_name_0": "Main site",
                    "spa_fallback_0": "on",
                    "domain_id": str(domain_id),
                    "hosting_mode": "root",
                },
                follow_redirects=True,
            )

        self.assertIn(b"https://example.com", response.data)
        with self.app.app_context():
            site = get_db().execute(
                "SELECT * FROM sites WHERE domain_id = ?",
                (domain_id,),
            ).fetchone()
        self.assertEqual(site["use_domain_root"], 1)
        self.assertIn("server_name example.com", site["nginx_config"])
        self.assertNotIn("server_name main-site.example.com", site["nginx_config"])
        self.assertIn(
            b"Cloudflare Tunnel must include this exact root hostname",
            response.data,
        )
        self.assertIn(b"its own exact route and DNS record", response.data)
        self.assertNotIn(b"wildcard", response.data.lower())
        self.assertIn(b"Keep <code>:8080</code>", response.data)

        dashboard = self.client.get("/")
        self.assertIn(b">example.com<", dashboard.data)
        self.assertNotIn(b"main-site.example.com", dashboard.data)

    def test_site_can_be_deployed_on_multiple_domains(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "multi-domain-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("multi", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        with self.app.app_context():
            database = get_db()
            primary_id = database.execute(
                "INSERT INTO domains (name) VALUES ('primary.example')"
            ).lastrowid
            alias_id = database.execute(
                "INSERT INTO domains (name) VALUES ('alias.example')"
            ).lastrowid
            database.commit()
        self.login_user(user_id)

        with patch("webmanager.services.RuntimeManager.start_site", return_value="nginx"):
            response = self.client.post(
                f"/repositories/{repository_id}/deploy",
                data={
                    "_csrf_token": self.csrf(),
                    "multi_deploy": "1",
                    "selected": "0",
                    "folder_0": "multi-domain-repo",
                    "site_name_0": "Multi Domain",
                    "spa_fallback_0": "on",
                    "domain_id": str(primary_id),
                    "additional_domain_ids": str(alias_id),
                    "hosting_mode": "subdomain",
                },
                follow_redirects=True,
            )

        self.assertIn(b"https://multi-domain.primary.example", response.data)
        self.assertIn(b"https://multi-domain.alias.example", response.data)
        self.assertIn(b"route every address of this site", response.data)
        with self.app.app_context():
            database = get_db()
            site = database.execute(
                "SELECT * FROM sites WHERE domain_id = ?",
                (primary_id,),
            ).fetchone()
            alias = database.execute(
                """
                SELECT * FROM site_domain_aliases
                WHERE site_id = ? AND domain_id = ?
                """,
                (site["id"], alias_id),
            ).fetchone()
        self.assertIsNotNone(alias)
        self.assertIn(
            "server_name multi-domain.primary.example multi-domain.alias.example;",
            site["nginx_config"],
        )

    def test_site_aliases_can_use_root_custom_subdomain_and_alternate_modes(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "alias-modes-repo"
        site_root = repository_root / "public"
        site_root.mkdir(parents=True)
        (site_root / "index.html").write_text("aliases", encoding="utf-8")
        repository_id = self.add_repository(user_id, site_root)
        site_id = self.add_site(user_id, repository_id, site_root)
        with self.app.app_context():
            database = get_db()
            primary_id = database.execute(
                "INSERT INTO domains (name) VALUES ('primary.example')"
            ).lastrowid
            alternate_id = database.execute(
                "INSERT INTO domains (name) VALUES ('alternate.example')"
            ).lastrowid
            custom_id = database.execute(
                "INSERT INTO domains (name) VALUES ('custom.example')"
            ).lastrowid
            root_id = database.execute(
                "INSERT INTO domains (name) VALUES ('root.example')"
            ).lastrowid
            database.commit()
        self.login_user(user_id)

        with patch.object(
            self.app.extensions["runtime_manager"],
            "sync_nginx_configs",
        ):
            response = self.client.post(
                f"/sites/{site_id}/settings",
                data={
                    "_csrf_token": self.csrf(),
                    "name": "Alias Modes",
                    "slug": "alias-modes",
                    "folder": "public",
                    "port": "43100",
                    "domain_id": str(primary_id),
                    "hosting_mode": "subdomain",
                    "alias_configuration": "1",
                    f"alias_enabled_{alternate_id}": "on",
                    f"alias_mode_{alternate_id}": "alternate",
                    f"alias_enabled_{custom_id}": "on",
                    f"alias_mode_{custom_id}": "subdomain",
                    f"alias_prefix_{custom_id}": "docs",
                    f"alias_enabled_{root_id}": "on",
                    f"alias_mode_{root_id}": "root",
                },
            )

        self.assertEqual(response.status_code, 303)
        with self.app.app_context():
            database = get_db()
            aliases = {
                row["domain_id"]: row
                for row in database.execute(
                    """
                    SELECT * FROM site_domain_aliases
                    WHERE site_id = ?
                    """,
                    (site_id,),
                ).fetchall()
            }
            site = database.execute(
                "SELECT * FROM sites WHERE id = ?",
                (site_id,),
            ).fetchone()
        self.assertIsNone(aliases[alternate_id]["hostname_prefix"])
        self.assertEqual(aliases[alternate_id]["use_domain_root"], 0)
        self.assertEqual(aliases[custom_id]["hostname_prefix"], "docs")
        self.assertEqual(aliases[root_id]["use_domain_root"], 1)
        self.assertIn("alias-modes.primary.example", site["nginx_config"])
        self.assertIn("alias-modes.alternate.example", site["nginx_config"])
        self.assertIn("docs.custom.example", site["nginx_config"])
        self.assertIn("root.example", site["nginx_config"])

        dashboard = self.client.get("/")
        self.assertIn(b"alias-modes.primary.example", dashboard.data)
        self.assertIn(b"+3 more addresses", dashboard.data)
        self.assertIn(b"docs.custom.example", dashboard.data)

        detail = self.client.get(f"/sites/{site_id}")
        self.assertIn(b"Root domain", detail.data)
        self.assertIn(b"Custom subdomain", detail.data)
        self.assertIn(b"Alias", detail.data)
        self.assertIn(b"docs.custom.example", detail.data)

    def test_custom_alias_subdomain_cannot_collide_with_another_site(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "alias-collision-repo"
        first_root = repository_root / "first"
        second_root = repository_root / "second"
        first_root.mkdir(parents=True)
        second_root.mkdir()
        (first_root / "index.html").write_text("first", encoding="utf-8")
        (second_root / "index.html").write_text("second", encoding="utf-8")
        repository_id = self.add_repository(user_id, first_root)
        first_site_id = self.add_site(user_id, repository_id, first_root)
        with self.app.app_context():
            database = get_db()
            database.execute(
                "UPDATE sites SET slug = 'first' WHERE id = ?",
                (first_site_id,),
            )
            database.commit()
        second_site_id = self.add_site(
            user_id,
            repository_id,
            second_root,
            port=43101,
        )
        with self.app.app_context():
            database = get_db()
            shared_id = database.execute(
                "INSERT INTO domains (name) VALUES ('shared.example')"
            ).lastrowid
            other_id = database.execute(
                "INSERT INTO domains (name) VALUES ('other.example')"
            ).lastrowid
            database.execute(
                "UPDATE sites SET domain_id = ? WHERE id = ?",
                (shared_id, first_site_id),
            )
            database.commit()
        self.login_user(user_id)

        response = self.client.post(
            f"/sites/{second_site_id}/settings",
            data={
                "_csrf_token": self.csrf(),
                "name": "Second",
                "slug": "second",
                "folder": "second",
                "port": "43101",
                "domain_id": str(other_id),
                "hosting_mode": "subdomain",
                "alias_configuration": "1",
                f"alias_enabled_{shared_id}": "on",
                f"alias_mode_{shared_id}": "subdomain",
                f"alias_prefix_{shared_id}": "first",
            },
            follow_redirects=True,
        )

        self.assertIn(b"first.shared.example is already used by Demo", response.data)
        with self.app.app_context():
            alias = get_db().execute(
                """
                SELECT 1 FROM site_domain_aliases
                WHERE site_id = ? AND domain_id = ?
                """,
                (second_site_id, shared_id),
            ).fetchone()
        self.assertIsNone(alias)

    def test_root_domain_alias_cannot_replace_an_existing_root_site(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "root-alias-conflict"
        first_root = repository_root / "first"
        second_root = repository_root / "second"
        first_root.mkdir(parents=True)
        second_root.mkdir()
        (first_root / "index.html").write_text("first", encoding="utf-8")
        (second_root / "index.html").write_text("second", encoding="utf-8")
        repository_id = self.add_repository(user_id, first_root)
        first_site_id = self.add_site(user_id, repository_id, first_root)
        with self.app.app_context():
            database = get_db()
            database.execute(
                "UPDATE sites SET slug = 'first' WHERE id = ?",
                (first_site_id,),
            )
            database.commit()
        second_site_id = self.add_site(
            user_id,
            repository_id,
            second_root,
            port=43101,
        )
        with self.app.app_context():
            database = get_db()
            occupied_id = database.execute(
                "INSERT INTO domains (name) VALUES ('occupied.example')"
            ).lastrowid
            primary_id = database.execute(
                "INSERT INTO domains (name) VALUES ('second.example')"
            ).lastrowid
            database.execute(
                """
                UPDATE sites
                SET domain_id = ?, use_domain_root = 1
                WHERE id = ?
                """,
                (occupied_id, first_site_id),
            )
            database.commit()
        self.login_user(user_id)

        response = self.client.post(
            f"/sites/{second_site_id}/settings",
            data={
                "_csrf_token": self.csrf(),
                "name": "Second",
                "slug": "second",
                "folder": "second",
                "port": "43101",
                "domain_id": str(primary_id),
                "additional_domain_ids": str(occupied_id),
                "hosting_mode": "root",
            },
            follow_redirects=True,
        )

        self.assertIn(b"occupied.example already has a site at its root", response.data)
        with self.app.app_context():
            aliases = get_db().execute(
                "SELECT COUNT(*) AS count FROM site_domain_aliases WHERE site_id = ?",
                (second_site_id,),
            ).fetchone()["count"]
        self.assertEqual(aliases, 0)

    def test_domain_root_can_only_be_assigned_to_one_site(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "root-conflict-repo"
        first_root = repository_root / "first"
        second_root = repository_root / "second"
        first_root.mkdir(parents=True)
        second_root.mkdir()
        (first_root / "index.html").write_text("first", encoding="utf-8")
        (second_root / "index.html").write_text("second", encoding="utf-8")
        repository_id = self.add_repository(user_id, first_root)
        first_site_id = self.add_site(user_id, repository_id, first_root)
        with self.app.app_context():
            database = get_db()
            database.execute(
                "UPDATE sites SET slug = 'first' WHERE id = ?",
                (first_site_id,),
            )
            database.commit()
        second_site_id = self.add_site(
            user_id,
            repository_id,
            second_root,
            port=43101,
        )
        with self.app.app_context():
            database = get_db()
            domain_id = database.execute(
                "INSERT INTO domains (name) VALUES ('example.com')"
            ).lastrowid
            database.commit()
        self.login_user(user_id)
        runtime = self.app.extensions["runtime_manager"]

        with patch.object(runtime, "sync_nginx_configs"):
            first = self.client.post(
                f"/sites/{first_site_id}/settings",
                data={
                    "_csrf_token": self.csrf(),
                    "name": "First",
                    "slug": "first",
                    "folder": "first",
                    "port": "43100",
                    "domain_id": str(domain_id),
                    "use_domain_root": "on",
                },
                follow_redirects=True,
            )
            second = self.client.post(
                f"/sites/{second_site_id}/settings",
                data={
                    "_csrf_token": self.csrf(),
                    "name": "Second",
                    "slug": "second",
                    "folder": "second",
                    "port": "43101",
                    "domain_id": str(domain_id),
                    "use_domain_root": "on",
                },
                follow_redirects=True,
            )

        self.assertIn(b"Site settings saved", first.data)
        self.assertIn(b"already has a site at its root", second.data)
        with self.app.app_context():
            root_sites = get_db().execute(
                """
                SELECT COUNT(*) AS count FROM sites
                WHERE domain_id = ? AND use_domain_root = 1
                """,
                (domain_id,),
            ).fetchone()["count"]
        self.assertEqual(root_sites, 1)

    def test_dashboard_hostname_cannot_be_used_as_site_root(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "dashboard-root-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("dashboard", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        with self.app.app_context():
            domain_id = get_db().execute(
                "SELECT id FROM domains WHERE name = 'webmanager.example'"
            ).fetchone()["id"]
        self.login_user(user_id)

        response = self.client.post(
            f"/repositories/{repository_id}/deploy",
            data={
                "_csrf_token": self.csrf(),
                "multi_deploy": "1",
                "selected": "0",
                "folder_0": ".",
                "site_name_0": "Conflict",
                "domain_id": str(domain_id),
                "use_domain_root": "on",
            },
            follow_redirects=True,
        )

        self.assertIn(
            b"The WebManager dashboard hostname cannot also host a site",
            response.data,
        )
        with self.app.app_context():
            self.assertEqual(
                get_db().execute("SELECT COUNT(*) AS count FROM sites").fetchone()[
                    "count"
                ],
                0,
            )

    def test_dashboard_alias_cannot_be_used_as_site_subdomain(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "dashboard-alias-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("dashboard", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        with self.app.app_context():
            database = get_db()
            database.execute(
                """
                INSERT INTO dashboard_domains (name)
                VALUES ('reserved.webmanager.example')
                """
            )
            database.commit()
            domain_id = database.execute(
                "SELECT id FROM domains WHERE name = 'webmanager.example'"
            ).fetchone()["id"]
        self.login_user(user_id)

        response = self.client.post(
            f"/repositories/{repository_id}/deploy",
            data={
                "_csrf_token": self.csrf(),
                "multi_deploy": "1",
                "selected": "0",
                "folder_0": "dashboard-alias-repo",
                "site_name_0": "Reserved",
                "domain_id": str(domain_id),
            },
            follow_redirects=True,
        )
        self.assertIn(
            b"The generated hostname is reserved for the WebManager dashboard",
            response.data,
        )

    def test_site_settings_can_change_folder_slug_port_and_fallback(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "settings-repo"
        original = repository_root / "public"
        replacement = repository_root / "dist"
        original.mkdir(parents=True)
        replacement.mkdir(parents=True)
        (original / "index.html").write_text("old", encoding="utf-8")
        (replacement / "index.htm").write_text("new", encoding="utf-8")
        repository_id = self.add_repository(user_id, original)
        site_id = self.add_site(user_id, repository_id, original)
        self.login_user(user_id)

        runtime = self.app.extensions["runtime_manager"]
        with patch.object(runtime, "sync_nginx_configs"):
            response = self.client.post(
                f"/sites/{site_id}/settings",
                data={
                    "_csrf_token": self.csrf(),
                    "name": "New Name",
                    "slug": "new-name",
                    "folder": "dist",
                    "port": "43101",
                },
                follow_redirects=True,
            )

        self.assertIn(b"Site settings saved", response.data)
        with self.app.app_context():
            site = get_db().execute(
                "SELECT * FROM sites WHERE id = ?", (site_id,)
            ).fetchone()
        self.assertEqual(site["name"], "New Name")
        self.assertEqual(site["slug"], "new-name")
        self.assertEqual(site["folder"], "dist")
        self.assertEqual(site["index_file"], "index.htm")
        self.assertEqual(site["port"], 43101)
        self.assertEqual(site["spa_fallback"], 0)
        self.assertIn("server_name new-name.webmanager.example", site["nginx_config"])

    def test_site_analytics_reads_structured_nginx_log(self):
        log_path = Path(self.app.config["NGINX_ROOT"]) / "access.log"
        log_path.write_text(
            "\n".join(
                (
                    json.dumps(
                        {
                            "time": recent(minutes=0),
                            "host": "demo.webmanager.example",
                            "status": 200,
                            "bytes": 512,
                            "client": "203.0.113.5, 127.0.0.1",
                            "uri": "/docs?x=1",
                        }
                    ),
                    json.dumps(
                        {
                            "time": recent(minutes=1),
                            "host": "other.webmanager.example",
                            "status": 200,
                            "bytes": 100,
                            "client": "203.0.113.6",
                            "uri": "/",
                        }
                    ),
                )
            ) + "\n",
            encoding="utf-8",
        )
        analytics = site_analytics(
            log_path,
            "demo.webmanager.example",
            days=30,
        )
        self.assertEqual(analytics["requests"], 1)
        self.assertEqual(analytics["visitors"], 1)
        self.assertEqual(analytics["bytes"], 512)
        self.assertEqual(analytics["top_paths"], [("/docs", 1)])

    def test_site_analytics_ignores_other_sites_that_only_mention_the_host(self):
        log_path = Path(self.app.config["NGINX_ROOT"]) / "access.log"
        entries = [
            {"time": recent(minutes=0), "host": "demo.example", "status": 200,
             "bytes": 10, "client": "203.0.113.5", "uri": "/"},
            # Another site whose request happens to contain this site's hostname.
            {"time": recent(minutes=1), "host": "other.example", "status": 200,
             "bytes": 99, "client": "203.0.113.6", "uri": "/redirect?to=demo.example"},
            {"time": recent(minutes=2), "host": "DEMO.example", "status": 404,
             "bytes": 5, "client": "203.0.113.7", "uri": "/missing"},
        ]
        log_path.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")

        analytics = site_analytics(log_path, "demo.example", days=30)

        self.assertEqual(analytics["requests"], 2)
        self.assertEqual(analytics["bytes"], 15)

    def test_not_found_page_has_navigation_and_status_code(self):
        user_id = self.add_user("alice")
        self.login_user(user_id)
        response = self.client.get("/definitely-not-a-page")
        self.assertEqual(response.status_code, 404)
        self.assertIn(b"Page not found", response.data)
        self.assertIn(b"Go to your sites", response.data)

    def test_site_subdomain_slugs_are_unique_across_users(self):
        alice_id = self.add_user("alice")
        bob_id = self.add_user("bob")
        repository_root = Path(self.temp_directory.name) / "shared-name-repos"
        alice_root = repository_root / "alice"
        bob_root = repository_root / "bob"
        alice_root.mkdir(parents=True)
        bob_root.mkdir(parents=True)
        (alice_root / "index.html").write_text("alice", encoding="utf-8")
        (bob_root / "index.html").write_text("bob", encoding="utf-8")
        alice_repository = self.add_repository(alice_id, alice_root)
        bob_repository = self.add_repository(bob_id, bob_root)

        with patch(
            "webmanager.services.RuntimeManager.start_site",
            return_value="builtin",
        ):
            self.login_user(alice_id)
            self.client.post(
                f"/repositories/{alice_repository}/deploy",
                data={
                    "_csrf_token": self.csrf(),
                    "site_name": "Demo",
                    "folder": "alice",
                },
            )
            self.login_user(bob_id)
            self.client.post(
                f"/repositories/{bob_repository}/deploy",
                data={
                    "_csrf_token": self.csrf(),
                    "site_name": "Demo",
                    "folder": "bob",
                },
            )

        with self.app.app_context():
            slugs = [
                row["slug"]
                for row in get_db().execute(
                    "SELECT slug FROM sites ORDER BY id"
                ).fetchall()
            ]
        self.assertEqual(slugs, ["demo", "demo-2"])

    def test_builtin_runtime_serves_the_selected_index(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "served-repo"
        repository_root.mkdir()
        (repository_root / "Index.HTML").write_text("<h1>Runtime works</h1>", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        config = build_site_config("Runtime", repository_root, "Index.HTML", port, True)
        with self.app.app_context():
            database = get_db()
            cursor = database.execute(
                """
                INSERT INTO sites (
                    user_id, repository_id, name, slug, folder, document_root,
                    index_file, port, spa_fallback, nginx_config
                ) VALUES (?, ?, 'Runtime', 'runtime', '.', ?, 'Index.HTML', ?, 1, ?)
                """,
                (user_id, repository_id, str(repository_root), port, config),
            )
            database.commit()
            site_id = cursor.lastrowid
            runtime = self.app.extensions["runtime_manager"]
            runtime.start_site(site_id)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as response:
                    self.assertIn(b"Runtime works", response.read())
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/client/route", timeout=5) as response:
                    self.assertIn(b"Runtime works", response.read())
            finally:
                runtime.stop_site(site_id)

    def test_management_pages_render_for_owned_site(self):
        user_id = self.add_user("alice", email="alice@example.com")
        repository_root = Path(self.temp_directory.name) / "render-repo"
        site_root = repository_root / "public"
        site_root.mkdir(parents=True)
        (site_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(user_id, site_root)
        site_id = self.add_site(user_id, repository_id, site_root)
        self.login_user(user_id)

        pages = {
            f"/repositories/{repository_id}/select": b"Name and address",
            f"/sites/{site_id}": b"Addresses",
            f"/sites/{site_id}/config": b"Nginx configuration",
        }
        for path, expected in pages.items():
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(expected, response.data)

    def test_repository_auto_refresh_schedule_can_be_set_and_disabled(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "scheduled-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        self.login_user(user_id)

        response = self.client.post(
            f"/repositories/{repository_id}/schedule",
            data={
                "_csrf_token": self.csrf(),
                "update_mode": "auto",
                "auto_update_every": "3",
                "auto_update_unit": "hours",
            },
            follow_redirects=True,
        )
        self.assertIn(b"install automatically every 3 hours", response.data)
        with self.app.app_context():
            repository = get_db().execute(
                "SELECT * FROM repositories WHERE id = ?",
                (repository_id,),
            ).fetchone()
            self.assertEqual(repository["auto_refresh_minutes"], 180)
            self.assertEqual(repository["update_mode"], "auto")
            self.assertIsNotNone(repository["next_refresh_at"])

        # Turning automatic installs off keeps the repository checked.
        response = self.client.post(
            f"/repositories/{repository_id}/schedule",
            data={"_csrf_token": self.csrf(), "update_mode": "approval"},
            follow_redirects=True,
        )
        self.assertIn(b"keeps checking every 15 minutes", response.data)
        with self.app.app_context():
            repository = get_db().execute(
                "SELECT * FROM repositories WHERE id = ?",
                (repository_id,),
            ).fetchone()
            self.assertEqual(repository["auto_refresh_minutes"], 15)
            self.assertEqual(repository["update_mode"], "approval")
            self.assertIsNotNone(repository["next_refresh_at"])

    def test_repository_auto_refresh_schedule_validates_interval(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "invalid-schedule-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        self.login_user(user_id)

        response = self.client.post(
            f"/repositories/{repository_id}/schedule",
            data={
                "_csrf_token": self.csrf(),
                "update_mode": "auto",
                "auto_update_every": "31",
                "auto_update_unit": "days",
            },
            follow_redirects=True,
        )
        self.assertIn(b"must run between", response.data)
        with self.app.app_context():
            repository = get_db().execute(
                "SELECT * FROM repositories WHERE id = ?",
                (repository_id,),
            ).fetchone()
            self.assertIsNone(repository["auto_refresh_minutes"])

    def test_site_actions_use_see_other_and_do_not_resubmit(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "prg-site-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        site_id = self.add_site(user_id, repository_id, repository_root)
        self.login_user(user_id)
        runtime = self.app.extensions["runtime_manager"]

        with patch.object(runtime, "stop_site") as stop:
            response = self.client.post(
                f"/sites/{site_id}/stop",
                data={"_csrf_token": self.csrf()},
            )
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["Location"], f"/sites/{site_id}")
            first_get = self.client.get(response.headers["Location"])
            refreshed = self.client.get(response.headers["Location"])

        self.assertEqual(first_get.status_code, 200)
        self.assertEqual(refreshed.status_code, 200)
        stop.assert_called_once_with(site_id)

    def test_invalid_site_settings_keep_the_users_edits(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "settings-prg-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        site_id = self.add_site(user_id, repository_id, repository_root)
        self.login_user(user_id)

        response = self.client.post(
            f"/sites/{site_id}/settings",
            data={
                "_csrf_token": self.csrf(),
                "name": "",
                "slug": "my-new-slug",
                "folder": ".",
                "port": "43100",
            },
        )

        # Invalid input re-shows the form with the user's edits kept.
        self.assertEqual(response.status_code, 422)
        self.assertIn(b'value="my-new-slug"', response.data)
        self.assertIn(b"Site name is required", response.data)

    def test_failed_initial_repository_clone_is_reported_and_cleaned_up(self):
        user_id = self.add_user("alice")
        self.login_user(user_id)

        with patch(
            "webmanager.deployments.clone_repository",
            side_effect=GitError("Repository authentication failed."),
        ):
            response = self.client.post(
                "/repositories/inspect",
                data={
                    "_csrf_token": self.csrf(),
                    "repository_url": "https://example.com/private.git",
                },
            )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["Location"], "/new")
        with self.app.app_context():
            count = get_db().execute("SELECT COUNT(*) FROM repositories").fetchone()[0]
        # A failed first clone is reported, not kept as a broken source.
        self.assertEqual(count, 0)

    def test_scheduled_refresh_rejects_update_that_breaks_deployed_site(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "protected-refresh-repo"
        site_root = repository_root / "public"
        site_root.mkdir(parents=True)
        (site_root / "index.html").write_text("live", encoding="utf-8")
        repository_id = self.add_repository(user_id, site_root)
        self.add_site(user_id, repository_id, site_root)
        manager = self.app.extensions["repository_refresh_manager"]

        def invalid_clone(_url, _target, _branch, validate_staging, **_kwargs):
            staging = Path(self.temp_directory.name) / "invalid-staging"
            staging.mkdir()
            validate_staging(staging)

        with patch(
            "webmanager.repository_refresh.clone_repository",
            side_effect=invalid_clone,
        ):
            result = manager.refresh(repository_id)

        self.assertEqual(result.status, "error")
        self.assertIn("deployed folder", result.message)
        self.assertEqual((site_root / "index.html").read_text(encoding="utf-8"), "live")
        with self.app.app_context():
            repository = get_db().execute(
                "SELECT * FROM repositories WHERE id = ?",
                (repository_id,),
            ).fetchone()
            self.assertIn("deployed folder", repository["error"])
            self.assertEqual(repository["update_state"], "failed")
            self.assertIsNotNone(repository["last_checked_at"])
            self.assertIn("deployed folder", repository["update_error"])

    def test_repository_update_state_tracks_checking_and_success(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "update-state-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        with self.app.app_context():
            database = get_db()
            database.execute(
                "UPDATE repositories SET current_commit = ? WHERE id = ?",
                ("a" * 40, repository_id),
            )
            database.commit()

        observed_states = []

        def current_clone(_url, target, _branch, validate_staging, **_kwargs):
            with self.app.app_context():
                observed_states.append(
                    get_db().execute(
                        "SELECT update_state FROM repositories WHERE id = ?",
                        (repository_id,),
                    ).fetchone()["update_state"]
                )
            target.mkdir(parents=True)
            (target / "index.html").write_text("hello", encoding="utf-8")
            validate_staging(target)

        manager = self.app.extensions["repository_refresh_manager"]
        with (
            patch(
                "webmanager.repository_refresh.clone_repository",
                side_effect=current_clone,
            ),
            patch(
                "webmanager.repository_refresh.repository_commit",
                return_value="a" * 40,
            ),
        ):
            result = manager.refresh(repository_id)

        self.assertEqual(result.status, "current")
        self.assertEqual(observed_states, ["checking"])
        with self.app.app_context():
            repository = get_db().execute(
                "SELECT * FROM repositories WHERE id = ?",
                (repository_id,),
            ).fetchone()
        self.assertEqual(repository["update_state"], "idle")
        self.assertIsNotNone(repository["last_checked_at"])
        self.assertIsNone(repository["update_error"])

    def test_due_repository_refreshes_are_dispatched(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "due-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        with self.app.app_context():
            database = get_db()
            database.execute(
                """
                UPDATE repositories
                SET auto_refresh_minutes = 15,
                    next_refresh_at = '2000-01-01 00:00:00'
                WHERE id = ?
                """,
                (repository_id,),
            )
            database.commit()

        manager = self.app.extensions["repository_refresh_manager"]
        with patch.object(manager, "refresh") as refresh:
            count = manager.run_due_once()

        self.assertEqual(count, 1)
        refresh.assert_called_once_with(repository_id, wait=False)

    def test_validated_update_waits_for_owner_approval(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "successful-schedule-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("old", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        with self.app.app_context():
            database = get_db()
            database.execute(
                """
                UPDATE repositories
                SET local_path = ?, auto_refresh_minutes = 20,
                    next_refresh_at = '2000-01-01 00:00:00',
                    error = 'old failure', current_commit = ?
                WHERE id = ?
                """,
                (str(repository_root), "a" * 40, repository_id),
            )
            database.commit()

        def staged_clone(_url, target, _branch, validate_staging, **_kwargs):
            target.mkdir(parents=True)
            (target / "index.html").write_text("new", encoding="utf-8")
            validate_staging(target)

        manager = self.app.extensions["repository_refresh_manager"]
        with (
            patch(
                "webmanager.repository_refresh.clone_repository",
                side_effect=staged_clone,
            ),
            patch(
                "webmanager.repository_refresh.repository_commit",
                return_value="b" * 40,
            ),
        ):
            result = manager.refresh(repository_id)

        self.assertEqual(result.status, "available")
        self.assertEqual(
            (repository_root / "index.html").read_text(encoding="utf-8"),
            "old",
        )
        with self.app.app_context():
            repository = get_db().execute(
                "SELECT * FROM repositories WHERE id = ?",
                (repository_id,),
            ).fetchone()
            self.assertEqual(repository["pending_commit"], "b" * 40)
            self.assertIsNone(repository["last_refreshed_at"])
            self.assertIsNotNone(repository["next_refresh_at"])
            self.assertIsNone(repository["error"])

        with patch("webmanager.repository_refresh.clone_repository") as clone:
            result = manager.refresh(repository_id)
        self.assertEqual(result.status, "available")
        clone.assert_not_called()

        with patch(
            "webmanager.repository_refresh.repository_commit",
            return_value="b" * 40,
        ):
            result = manager.apply_pending(repository_id)

        self.assertEqual(result.status, "applied")
        self.assertEqual(
            (repository_root / "index.html").read_text(encoding="utf-8"),
            "new",
        )
        with self.app.app_context():
            repository = get_db().execute(
                "SELECT * FROM repositories WHERE id = ?",
                (repository_id,),
            ).fetchone()
            self.assertEqual(repository["current_commit"], "b" * 40)
            self.assertIsNone(repository["pending_commit"])
            self.assertIsNotNone(repository["last_refreshed_at"])

    def test_force_update_overrides_a_failed_safety_check(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "force-update-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("old", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        self.add_site(user_id, repository_id, repository_root)
        with self.app.app_context():
            database = get_db()
            database.execute(
                "UPDATE repositories SET local_path = ?, current_commit = ? WHERE id = ?",
                (str(repository_root), "a" * 40, repository_id),
            )
            database.commit()

        def clone_missing_index(_url, target, _branch, validate_staging, **_kwargs):
            # The new commit doesn't have index.html; a real safety check
            # would reject it, and would clean up its own staging directory
            # (like the real clone_repository does) before raising.
            target.mkdir(parents=True)
            if validate_staging is not None:
                try:
                    validate_staging(target)
                except GitError:
                    shutil.rmtree(target)
                    raise

        manager = self.app.extensions["repository_refresh_manager"]
        self.login_user(user_id)

        with (
            patch("webmanager.repository_refresh.clone_repository", side_effect=clone_missing_index),
            patch("webmanager.repository_refresh.repository_commit", return_value="b" * 40),
        ):
            result = manager.refresh(repository_id)
        self.assertEqual(result.status, "error")
        self.assertIn("would remove", result.message)
        self.assertEqual(
            (repository_root / "index.html").read_text(encoding="utf-8"), "old"
        )
        with self.app.app_context():
            repository = get_db().execute(
                "SELECT * FROM repositories WHERE id = ?", (repository_id,)
            ).fetchone()
            self.assertEqual(repository["update_state"], "failed")

        sources_page = self.client.get("/?view=sources")
        self.assertIn(b"Last update failed", sources_page.data)
        self.assertIn(b"Force update anyway", sources_page.data)

        with (
            patch("webmanager.repository_refresh.clone_repository", side_effect=clone_missing_index),
            patch("webmanager.repository_refresh.repository_commit", return_value="b" * 40),
        ):
            response = self.client.post(
                f"/repositories/{repository_id}/updates/force",
                data={"_csrf_token": self.csrf()},
                follow_redirects=True,
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"applied", response.data.lower())
        self.assertFalse((repository_root / "index.html").exists())
        with self.app.app_context():
            repository = get_db().execute(
                "SELECT * FROM repositories WHERE id = ?", (repository_id,)
            ).fetchone()
            self.assertEqual(repository["current_commit"], "b" * 40)
            self.assertEqual(repository["update_state"], "idle")
            self.assertIsNone(repository["error"])
            self.assertIsNone(repository["pending_commit"])

    def test_automatic_update_mode_applies_validated_update(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "automatic-update-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("old", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        with self.app.app_context():
            database = get_db()
            database.execute(
                """
                UPDATE repositories
                SET local_path = ?, update_mode = 'auto', current_commit = ?
                WHERE id = ?
                """,
                (str(repository_root), "a" * 40, repository_id),
            )
            database.commit()

        def staged_clone(_url, target, _branch, validate_staging, **_kwargs):
            target.mkdir(parents=True)
            (target / "index.html").write_text("new", encoding="utf-8")
            validate_staging(target)

        manager = self.app.extensions["repository_refresh_manager"]
        with (
            patch(
                "webmanager.repository_refresh.clone_repository",
                side_effect=staged_clone,
            ),
            patch(
                "webmanager.repository_refresh.repository_commit",
                return_value="b" * 40,
            ),
        ):
            result = manager.refresh(repository_id)

        self.assertEqual(result.status, "applied")
        self.assertEqual(
            (repository_root / "index.html").read_text(encoding="utf-8"),
            "new",
        )

    def test_applied_repository_update_restarts_running_sites(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "restart-update-repo"
        site_root = repository_root / "public"
        site_root.mkdir(parents=True)
        (site_root / "index.html").write_text("old", encoding="utf-8")
        repository_id = self.add_repository(user_id, site_root)
        site_id = self.add_site(
            user_id,
            repository_id,
            site_root,
            status="running",
            runtime_backend="nginx",
        )
        pending = repository_root.parent / f".{repository_root.name}.pending"
        (pending / "public").mkdir(parents=True)
        (pending / "public" / "index.html").write_text("new", encoding="utf-8")
        with self.app.app_context():
            database = get_db()
            database.execute(
                """
                UPDATE repositories
                SET local_path = ?, pending_path = ?, pending_commit = ?
                WHERE id = ?
                """,
                (
                    str(repository_root),
                    str(pending),
                    "b" * 40,
                    repository_id,
                ),
            )
            database.commit()

        manager = self.app.extensions["repository_refresh_manager"]
        runtime = self.app.extensions["runtime_manager"]
        with (
            patch(
                "webmanager.repository_refresh.repository_commit",
                return_value="b" * 40,
            ),
            patch.object(runtime, "restart_site", return_value="nginx") as restart,
        ):
            result = manager.apply_pending(repository_id)

        self.assertEqual(result.status, "applied")
        restart.assert_called_once_with(site_id)

    def test_due_refresh_skips_repository_already_being_updated(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "busy-refresh-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        manager = self.app.extensions["repository_refresh_manager"]

        with manager.repository_lock(repository_id):
            result = manager.refresh(repository_id, wait=False)

        self.assertEqual(result.status, "busy")

    def test_config_editor_rejects_removing_assigned_port(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        config = build_site_config("Demo", repository_root, "index.html", 43100, True)

        with self.app.app_context():
            database = get_db()
            cursor = database.execute(
                """
                INSERT INTO sites (
                    user_id, repository_id, name, slug, folder, document_root,
                    index_file, port, spa_fallback, nginx_config
                ) VALUES (?, ?, 'Demo', 'demo', '.', ?, 'index.html', 43100, 1, ?)
                """,
                (user_id, repository_id, str(repository_root), config),
            )
            database.commit()
            site_id = cursor.lastrowid

        self.login_user(user_id)
        response = self.client.post(
            f"/sites/{site_id}/config",
            data={"_csrf_token": self.csrf(), "nginx_config": "server { listen 9999; }"},
            follow_redirects=True,
        )
        self.assertIn(b"assigned document root", response.data)

        with self.app.app_context():
            saved = get_db().execute("SELECT nginx_config FROM sites WHERE id = ?", (site_id,)).fetchone()
            self.assertEqual(saved["nginx_config"], config)

    def test_site_delete_keeps_record_when_runtime_cannot_stop(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "delete-site-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        site_id = self.add_site(user_id, repository_id, repository_root)
        self.login_user(user_id)

        runtime = self.app.extensions["runtime_manager"]
        with patch.object(
            runtime,
            "stop_site",
            side_effect=RuntimeErrorDetail("reload failed"),
        ):
            response = self.client.post(
                f"/sites/{site_id}/delete",
                data={"_csrf_token": self.csrf()},
                follow_redirects=True,
            )

        self.assertIn(b"was not deleted", response.data)
        with self.app.app_context():
            saved = get_db().execute("SELECT id FROM sites WHERE id = ?", (site_id,)).fetchone()
            self.assertIsNotNone(saved)

    def test_repository_delete_does_not_remove_unmanaged_path(self):
        user_id = self.add_user("alice")
        external = Path(self.temp_directory.name) / "external-content"
        external.mkdir()
        (external / "index.html").write_text("keep me", encoding="utf-8")
        with self.app.app_context():
            database = get_db()
            cursor = database.execute(
                """
                INSERT INTO repositories (user_id, name, url, local_path, status)
                VALUES (?, 'external', 'https://example.com/external.git', ?, 'ready')
                """,
                (user_id, str(external)),
            )
            database.commit()
            repository_id = cursor.lastrowid
        self.login_user(user_id)

        response = self.client.post(
            f"/repositories/{repository_id}/delete",
            data={"_csrf_token": self.csrf()},
            follow_redirects=True,
        )

        self.assertIn(b"unsafe stored path was not removed", response.data)
        self.assertTrue((external / "index.html").exists())
        with self.app.app_context():
            saved = get_db().execute(
                "SELECT id FROM repositories WHERE id = ?",
                (repository_id,),
            ).fetchone()
            self.assertIsNone(saved)

    def test_builtin_launch_failure_is_recorded(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "launch-failure-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        site_id = self.add_site(user_id, repository_id, repository_root)

        with self.app.app_context(), patch(
            "webmanager.services.subprocess.Popen",
            side_effect=OSError("permission denied"),
        ):
            with self.assertRaises(RuntimeErrorDetail):
                self.app.extensions["runtime_manager"].start_site(site_id)
            site = get_db().execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()

        self.assertEqual(site["status"], "error")
        self.assertIn("permission denied", site["last_error"])

    def test_builtin_runtime_waits_for_listener_readiness(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "slow-runtime-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        site_id = self.add_site(user_id, repository_id, repository_root)

        process = SimpleNamespace(
            pid=43210,
            poll=lambda: None,
            terminate=lambda: None,
        )
        connection_attempts = []

        def delayed_connection(*_args, **_kwargs):
            connection_attempts.append(1)
            if len(connection_attempts) < 3:
                raise ConnectionRefusedError
            return socket.socket()

        with (
            self.app.app_context(),
            patch("webmanager.services.subprocess.Popen", return_value=process),
            patch(
                "webmanager.services.socket.create_connection",
                side_effect=delayed_connection,
            ),
            patch("webmanager.services.time.sleep"),
        ):
            backend = self.app.extensions["runtime_manager"].start_site(site_id)

        self.assertEqual(backend, "builtin")
        self.assertEqual(len(connection_attempts), 3)

    def test_nginx_stop_rolls_back_state_when_reload_fails(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "nginx-stop-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        site_id = self.add_site(
            user_id,
            repository_id,
            repository_root,
            status="running",
            runtime_backend="nginx",
        )
        fake_nginx = Path(self.temp_directory.name) / "fake-nginx"
        fake_nginx.write_text("", encoding="utf-8")
        self.app.config["NGINX_BINARY"] = str(fake_nginx)
        runtime = self.app.extensions["runtime_manager"]

        with self.app.app_context(), patch.object(
            runtime,
            "_restart_nginx",
            side_effect=RuntimeErrorDetail("reload failed"),
        ):
            with self.assertRaises(RuntimeErrorDetail):
                runtime.stop_site(site_id)
            site = get_db().execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()

        self.assertEqual(site["status"], "running")
        self.assertEqual(site["runtime_backend"], "nginx")

    def test_nginx_stop_removes_route_with_graceful_reload(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "nginx-stop-success"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hello", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root)
        site_id = self.add_site(
            user_id,
            repository_id,
            repository_root,
            status="running",
            runtime_backend="nginx",
        )
        fake_nginx = Path(self.temp_directory.name) / "fake-nginx-success"
        fake_nginx.write_text("", encoding="utf-8")
        self.app.config["NGINX_BINARY"] = str(fake_nginx)
        runtime = self.app.extensions["runtime_manager"]

        with self.app.app_context():
            runtime.sync_nginx_configs()
            config_files = list(
                (Path(self.app.config["NGINX_ROOT"]) / "conf.d").glob("*.conf")
            )
            self.assertEqual(len(config_files), 1)
            with patch.object(runtime, "_reload_nginx") as reload, patch.object(
                runtime, "_restart_nginx"
            ) as restart:
                runtime.stop_site(site_id)
            site = get_db().execute(
                "SELECT * FROM sites WHERE id = ?",
                (site_id,),
            ).fetchone()

        # A graceful reload keeps the dashboard request (often proxied through
        # this same Nginx) alive; a hard restart caused a 502.
        reload.assert_called_once_with()
        restart.assert_not_called()
        self.assertEqual(site["status"], "stopped")
        self.assertFalse(config_files[0].exists())


class ServiceUnitTests(unittest.TestCase):
    def test_site_config_routing_migration_is_stable_and_loopback_only(self):
        root = Path.cwd()
        original = build_site_config(
            "Demo",
            root,
            "index.html",
            8123,
            True,
        )
        routed = route_site_config(
            original,
            8123,
            "demo.webmanager.example",
            8090,
        )

        self.assertEqual(
            routed,
            route_site_config(
                routed,
                8123,
                "demo.webmanager.example",
                8090,
            ),
        )
        self.assertIn("listen 127.0.0.1:8123;", routed)
        self.assertIn("listen 127.0.0.1:8090;", routed)
        self.assertNotIn("listen [::]:8123;", routed)
        validate_site_config(
            routed,
            root,
            8123,
            "demo.webmanager.example",
            8090,
        )

    def test_site_config_supports_multiple_server_names(self):
        root = Path.cwd()
        hostnames = (
            "demo.primary.example",
            "demo.alias.example",
        )
        config = build_site_config(
            "Demo",
            root,
            "index.html",
            8123,
            True,
            hostnames,
            8090,
        )

        self.assertIn(
            "server_name demo.primary.example demo.alias.example;",
            config,
        )
        validate_site_config(config, root, 8123, hostnames, 8090)

    def test_nginx_site_gateway_template_is_valid_nginx(self):
        import shutil
        import subprocess
        import tempfile

        # Opt-in: `nginx -t` opens listening sockets, so it must never run as
        # part of the tests that gate a program update on a production server.
        if not os.environ.get("WEBMANAGER_TEST_NGINX"):
            self.skipTest("set WEBMANAGER_TEST_NGINX=1 to run the real nginx syntax check")
        nginx = shutil.which("nginx")
        if not nginx:
            self.skipTest("nginx is not installed")
        root = Path(__file__).resolve().parent.parent
        template = (root / "deploy" / "debian" / "nginx-sites.conf").read_text(
            encoding="utf-8"
        )
        rendered = template.replace("@SITE_GATEWAY_PORT@", "18190").replace(
            "@APP_PORT@", "15100"
        )
        self.assertNotIn("@SITE_GATEWAY_PORT@", rendered)
        self.assertNotIn("@APP_PORT@", rendered)
        # Use unprivileged ports and skip IPv6 so the syntax test runs anywhere.
        rendered = (
            rendered.replace("listen 80;", "listen 18181;")
            .replace("listen 8080 default_server;", "listen 18180 default_server;")
        )
        rendered = "\n".join(
            line for line in rendered.splitlines() if "listen [::]" not in line
        )
        with tempfile.TemporaryDirectory() as directory:
            main = Path(directory) / "nginx.conf"
            main.write_text(
                f"pid {directory}/nginx.pid;\nerror_log {directory}/error.log;\n"
                "events {}\nhttp {\n"
                f"  client_body_temp_path {directory}/a;\n  proxy_temp_path {directory}/b;\n"
                f"  fastcgi_temp_path {directory}/c;\n  uwsgi_temp_path {directory}/d;\n"
                f"  scgi_temp_path {directory}/e;\n  access_log off;\n{rendered}\n}}\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [nginx, "-t", "-c", str(main), "-p", directory],
                capture_output=True,
                text=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_runtime_requirements_include_authlib_requests_integration(self):
        root = Path(__file__).resolve().parent.parent
        requirements = (root / "requirements.txt").read_text(
            encoding="utf-8"
        )

        self.assertRegex(requirements, r"(?m)^Authlib[<>=]")
        self.assertRegex(requirements, r"(?m)^requests[<>=]")

    def test_debian_self_updater_has_required_safety_controls(self):
        root = Path(__file__).resolve().parent.parent
        updater = (root / "deploy" / "debian" / "update.sh").read_text(
            encoding="utf-8"
        )
        timer = (root / "deploy" / "debian" / "webmanager-update.timer").read_text(
            encoding="utf-8"
        )
        path_unit = (
            root / "deploy" / "debian" / "webmanager-update.path"
        ).read_text(encoding="utf-8")
        service = (
            root / "deploy" / "debian" / "webmanager-update.service"
        ).read_text(encoding="utf-8")
        installer = (root / "deploy" / "debian" / "install.sh").read_text(
            encoding="utf-8"
        )
        uninstaller = (
            root / "deploy" / "debian" / "uninstall.sh"
        ).read_text(encoding="utf-8")
        setup = (root / "setup.sh").read_text(encoding="utf-8")

        self.assertIn("https://github", updater)
        self.assertIn("merge-base --is-ancestor", updater)
        self.assertIn('"$python" -m unittest discover', updater)
        self.assertIn("Reusing installed Python dependencies", updater)
        self.assertIn(
            "Tests failed with installed dependencies; retrying in a clean environment.",
            updater,
        )
        # A failed update says why: the failing tests and the end of the output,
        # and a retry that cannot even be set up does not hide the real failure.
        self.assertIn("summarize_log()", updater)
        self.assertIn("compgen -e | grep '^WEBMANAGER_'", updater)
        self.assertIn("The approved update failed its application test suite", updater)
        self.assertIn("FIRST_TEST_FAILURE=$(summarize_log", updater)
        self.assertIn("UPDATE_STAGE=installing_dependencies", updater)
        self.assertIn("UPDATE_STAGE=preflighting_install", updater)
        self.assertIn("source.backup(target)", updater)
        self.assertIn('"runtime_manager"].sync_nginx_configs()', updater)
        self.assertIn('app.test_client().get("/healthz")', updater)
        self.assertIn(
            "The running installation was not stopped.",
            updater,
        )
        self.assertLess(
            updater.index("UPDATE_STAGE=preflighting_install"),
            updater.rindex('systemctl stop webmanager\n'),
        )
        self.assertIn("--retries 5", updater)
        self.assertIn("REUSE_VENV=0", installer)
        self.assertIn("Reusing the installed Python environment", installer)
        self.assertIn('chmod 0755 "$APP_DIR/.venv"', installer)
        self.assertNotIn("UPDATER_WAS_ENABLED", installer)
        for option in ("--replica-of)", "--peer-token)", "--peers)"):
            self.assertIn(option, installer)
        self.assertIn("systemctl enable --now webmanager-update.path", installer)
        self.assertIn(
            "Leaving updater triggers unchanged during the active self-update.",
            installer,
        )
        self.assertIn(
            '"$UPDATER_STATE/requests/install.commit"',
            installer,
        )
        self.assertIn('"state": "current"', installer)
        self.assertIn(
            "WebManager was installed successfully by manual setup.",
            installer,
        )
        self.assertIn(
            "No previous Python environment existed; keeping the validated replacement.",
            installer,
        )
        self.assertIn(
            "Building a replacement Python environment before changing the active one.",
            installer,
        )
        self.assertIn('mktemp -d "$APP_DIR/.venv.build.XXXXXX"', installer)
        self.assertIn('mv "$APP_DIR/.venv" "$OLD_VENV"', installer)
        self.assertIn('mv "$NEW_VENV" "$APP_DIR/.venv"', installer)
        self.assertIn("The replacement Python environment failed validation.", installer)
        self.assertIn("The installed Python environment failed validation.", installer)
        self.assertIn(
            "Restored the previous Python environment after installation failure.",
            installer,
        )
        self.assertIn("set +e", installer)
        self.assertIn(
            "if [[ $SELF_UPDATE -eq 0 && $restored -eq 1 ]]; then",
            installer,
        )
        self.assertIn("VENV_SWAPPED=1", installer)
        self.assertIn("INSTALL_SUCCEEDED=1", installer)
        self.assertGreater(
            installer.index('printf \'%s\\n\' "$SOURCE_COMMIT"'),
            installer.index("if [[ $READY -ne 1 ]]"),
        )
        self.assertGreater(
            installer.index('rm -rf "$OLD_VENV"'),
            installer.index("if [[ $READY -ne 1 ]]"),
        )
        self.assertLess(
            installer.index("INSTALL_SUCCEEDED=1"),
            installer.index('rm -rf "$OLD_VENV"'),
        )
        self.assertIn("rollback()", updater)
        self.assertIn("wait_for_webmanager()", updater)
        self.assertIn("restore_directory_contents()", updater)
        self.assertIn(
            'restore_directory_contents "$BACKUP_DIR/app" "$APP_DIR"',
            updater,
        )
        self.assertNotIn('rm -rf "$APP_DIR"', updater)
        self.assertNotIn('rm -rf "$DATA_DIR"', updater)
        self.assertNotIn('rm -rf "$CONFIG_DIR"', updater)
        self.assertIn("SERVICE_WAS_STOPPED=1", updater)
        self.assertIn("UPDATE_STAGE=verifying_install", updater)
        self.assertIn(
            "Updater exited while WebManager was offline; attempting emergency recovery.",
            updater,
        )
        self.assertGreaterEqual(updater.count("wait_for_webmanager"), 3)
        self.assertIn("systemctl reset-failed webmanager", updater)
        self.assertIn(
            "Rollback restored the files, but WebManager did not become healthy.",
            updater,
        )
        self.assertIn("flock -n", updater)
        self.assertIn("APPROVED_COMMIT", updater)
        self.assertIn("sync_data_backup()", updater)
        self.assertIn("Preparing the data backup while WebManager remains online.", updater)
        self.assertIn('sync_data_backup "$DATA_BACKUP_DIR"', updater)
        self.assertIn(
            'restore_data_backup "$DATA_BACKUP_DIR" "$DATA_DIR"',
            updater,
        )
        # Big rebuildable data is not backed up, so a rollback must never wipe
        # it: it only puts back what the backup holds.
        self.assertIn(
            'DATA_BACKUP_EXCLUDES="repositories logs app-work app-backups backups"', updater
        )
        self.assertNotIn('restore_directory_contents "$DATA_BACKUP_DIR"', updater)
        self.assertIn("Not enough free disk space", updater)
        self.assertLess(
            updater.index("UPDATE_STAGE=checking_space"),
            updater.index("UPDATE_STAGE=backing_up"),
        )
        # Installing by themselves: on only when a super admin asked for it, and
        # a version that keeps failing is not hammered every 15 minutes.
        self.assertIn("AUTO_FILE=$STATE_DIR/requests/auto-install", updater)
        self.assertIn("AUTO_INSTALL=1", updater)
        self.assertIn('FAILURE_RECORD=$STATE_DIR/last-failure', updater)
        self.assertIn("AUTO_RETRY_MINUTES=360", updater)
        # A server far behind the tip is still judged (the clone is shallow).
        self.assertIn("fetch --quiet --unshallow", updater)
        # The web app is told which repository and branch the updater follows.
        self.assertIn('"repository": repository or None', updater)
        self.assertNotIn("webmanager-data.tar.gz", updater)
        self.assertIn("waiting for super-admin approval", updater)
        self.assertIn("OnUnitActiveSec=15min", timer)
        self.assertIn("Persistent=true", timer)
        self.assertIn("PathChanged=", path_unit)
        self.assertIn("requests/check", path_unit)
        self.assertIn("ProtectSystem=full", service)
        self.assertIn("ReadWritePaths=/opt/webmanager", service)
        # Paths that may not exist on every server are optional ("-"), or the
        # service would refuse to start at all.
        self.assertIn(
            "ReadWritePaths=-/etc/nginx/sites-available",
            service,
        )
        self.assertIn("ReadWritePaths=-/etc/logrotate.d", service)
        self.assertIn(
            "ReadWritePaths=/usr/local/sbin",
            service,
        )
        self.assertIn("--self-update", installer)
        # An update never fails just because Nginx refuses the new files: it
        # puts the old ones back and says so. Servers without IPv6 keep working.
        self.assertIn("restore_nginx_files()", installer)
        self.assertIn("was not applied; the previous one is still in use", installer)
        self.assertIn("drop_ipv6_listeners", installer)
        self.assertIn("/proc/net/if_inet6", installer)
        # The updater's sandbox cannot change firewall rules.
        self.assertIn("Firewall rules are left as they are during an update.", installer)
        self.assertIn("awk '{print $1}' || true)", installer)
        self.assertIn("--auto-update)", installer)
        self.assertIn("deploy/debian/doctor.sh", installer)
        self.assertIn("deploy/debian/restore.sh", installer)
        restore = (root / "deploy" / "debian" / "restore.sh").read_text(encoding="utf-8")
        self.assertIn("systemctl stop webmanager", restore)
        self.assertIn("run.py restore", restore)
        self.assertIn("--with-settings", restore)
        self.assertIn("sudo webmanager-doctor", installer)
        self.assertIn("ensure_replication_location", installer)
        self.assertIn('set_env WEBMANAGER_UPDATE_REPOSITORY "$UPDATE_REPOSITORY"', installer)
        self.assertIn(
            "https://github.com/coolguy1333/WebManager.git", installer
        )
        self.assertIn("Keeping existing $UPDATER_ENV", installer)
        self.assertIn("webmanager-update.timer", installer)
        self.assertIn("webmanager-update.path", installer)
        sites_template = (
            root / "deploy" / "debian" / "nginx-sites.conf"
        ).read_text(encoding="utf-8")
        self.assertIn("nginx-sites.conf", installer)
        self.assertIn("@SITE_GATEWAY_PORT@", installer)
        self.assertIn("site gateway the explicit", sites_template)
        self.assertIn("server_name $DASHBOARD_HOST", installer)
        self.assertIn("listen 8080 default_server;", sites_template)
        self.assertIn("listen [::]:8080 default_server;", sites_template)
        # Opened by IP address, WebManager must still see the port (it builds
        # the join command and hook addresses from the address it was opened at).
        self.assertIn("proxy_set_header Host $webmanager_upstream_host;", sites_template)
        self.assertIn("$http_host;", sites_template)
        # Other servers reach the peer endpoints by IP address, and a
        # visitor-supplied client-IP header is only believed from a trusted edge.
        self.assertIn("$webmanager_upstream_port", sites_template)
        self.assertIn("location ^~ /replication/", sites_template)
        self.assertIn("$webmanager_trusted_edge", sites_template)
        self.assertIn("webmanager-uninstall", installer)
        self.assertNotIn(
            'set_env_value WEBMANAGER_SITE_PUBLIC_SCHEME "https"',
            installer,
        )
        self.assertIn("WEBMANAGER_GOOGLE_CLIENT_SECRET", setup)
        self.assertIn('bash "$SCRIPT_DIR/configure-google.sh"', setup)
        self.assertIn("Initial deployment domain:", setup)
        self.assertIn("Default deployment domain added:", setup)
        self.assertIn("WEBMANAGER_INITIAL_SITE_BASE_DOMAIN", setup)
        self.assertIn("INSERT INTO domains (name, is_default)", setup)
        self.assertLess(
            setup.index("Initial deployment domain:"),
            setup.rindex('bash "$SCRIPT_DIR/deploy/debian/install.sh" "$@"'),
        )
        # Joining a primary asks nothing: no domain, no Google setup.
        self.assertIn("JOINING_AS_REPLICA=1", setup)
        self.assertLess(setup.index("JOINING_AS_REPLICA -eq 1"), setup.index("Initial deployment domain:"))
        self.assertIn("deploy/debian/promote.sh", installer)
        self.assertIn("/mesh/join-info", installer)
        self.assertIn('rm -f "$DATA_DIR/promoted"', installer)
        self.assertNotIn("Configure Google sign-in now?", setup)
        self.assertNotIn(
            'set_env_value WEBMANAGER_SITE_BASE_DOMAIN "$SITE_BASE_DOMAIN"',
            installer,
        )
        self.assertIn("WEBMANAGER_INITIAL_SITE_BASE_DOMAIN", installer)

        google_setup = (root / "configure-google.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            r"^[A-Za-z0-9._-]+\.apps\.googleusercontent\.com$",
            google_setup,
        )
        self.assertIn("Client secret is required. Try again.", google_setup)
        self.assertIn("Allowed emails, comma-separated", google_setup)
        self.assertIn("Leave the list empty? [y/N]:", google_setup)
        self.assertIn("HTTPS coverage for every site address", google_setup)
        self.assertNotIn("*.$SITE_BASE_DOMAIN", google_setup)
        self.assertIn("Hosted site base domain", google_setup)
        self.assertIn("CONFIGURED_SITE_BASE_DOMAIN", google_setup)
        self.assertIn("server_name $PUBLIC_HOST", google_setup)
        self.assertIn("nginx-sites.conf", google_setup)
        self.assertIn(
            'set_env WEBMANAGER_SITE_PUBLIC_SCHEME "$SITE_PUBLIC_SCHEME"',
            google_setup,
        )
        self.assertIn("Cloudflare Tunnel", google_setup)
        self.assertIn("systemctl stop webmanager-update.service", uninstaller)
        self.assertIn("Configuration remains in $CONFIG_DIR", uninstaller)
        self.assertIn('rm -rf "$CONFIG_DIR"', uninstaller)

    def test_legacy_user_schema_migrates_without_losing_users(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database_path = root / "legacy.sqlite3"
            database = sqlite3.connect(database_path)
            database.executescript(
                """
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                INSERT INTO users (username, password_hash)
                VALUES ('legacy-user', 'old-password-hash');
                """
            )
            database.commit()
            database.close()

            app = create_app(
                {
                    "TESTING": True,
                    "SECRET_KEY": "test",
                    "DATABASE": str(database_path),
                    "REPOSITORY_ROOT": str(root / "repositories"),
                    "NGINX_ROOT": str(root / "nginx"),
                    "LOG_ROOT": str(root / "logs"),
                }
            )
            with app.app_context():
                columns = {
                    row["name"]
                    for row in get_db().execute("PRAGMA table_info(users)").fetchall()
                }
                user = get_db().execute(
                    "SELECT * FROM users WHERE username = 'legacy-user'"
                ).fetchone()
            self.assertIn("google_sub", columns)
            self.assertIn("email", columns)
            self.assertIn("is_admin", columns)
            self.assertIn("is_active", columns)
            self.assertEqual(user["password_hash"], "old-password-hash")
            self.assertEqual(user["is_admin"], 1)

    def test_legacy_repository_schema_gains_refresh_schedule_columns(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database_path = root / "legacy-repositories.sqlite3"
            database = sqlite3.connect(database_path)
            database.executescript(
                """
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE repositories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    branch TEXT,
                    local_path TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ready',
                    error TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            database.commit()
            database.close()

            app = create_app(
                {
                    "TESTING": True,
                    "SECRET_KEY": "test",
                    "DATABASE": str(database_path),
                    "REPOSITORY_ROOT": str(root / "repositories"),
                    "NGINX_ROOT": str(root / "nginx"),
                    "LOG_ROOT": str(root / "logs"),
                }
            )
            with app.app_context():
                columns = {
                    row["name"]
                    for row in get_db().execute(
                        "PRAGMA table_info(repositories)"
                    ).fetchall()
                }

            self.assertIn("auto_refresh_minutes", columns)
            self.assertIn("next_refresh_at", columns)
            self.assertIn("last_refreshed_at", columns)
            self.assertIn("last_checked_at", columns)
            self.assertIn("last_update_at", columns)
            self.assertIn("update_state", columns)
            self.assertIn("update_error", columns)
            self.assertIn("update_mode", columns)
            self.assertIn("current_commit", columns)
            self.assertIn("pending_path", columns)
            self.assertIn("pending_commit", columns)

    def test_external_data_directory_becomes_flask_instance_path(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"WEBMANAGER_DATA_DIR": directory}):
                app = create_app({"TESTING": True, "SECRET_KEY": "test"})
            self.assertEqual(Path(app.instance_path), Path(directory).resolve())
            self.assertEqual(Path(app.config["DATABASE"]), Path(directory) / "webmanager.sqlite3")

    def test_index_discovery_and_safe_folder_resolution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "index.html").write_text("root", encoding="utf-8")
            (root / "docs").mkdir()
            (root / "docs" / "index.htm").write_text("docs", encoding="utf-8")
            (root / "node_modules").mkdir()
            (root / "node_modules" / "index.html").write_text("ignored", encoding="utf-8")

            candidates = find_index_folders(root)
            self.assertEqual([item["folder"] for item in candidates], [".", "docs"])
            self.assertEqual(resolve_folder(root, "docs"), (root / "docs").resolve())
            with self.assertRaises(GitError):
                resolve_folder(root, "../outside")

    def test_repository_url_validation_rejects_local_paths(self):
        self.assertEqual(
            validate_repo_url("https://github.com/example/site.git"),
            "https://github.com/example/site.git",
        )
        self.assertEqual(
            validate_repo_url("git@github.com:example/site.git"),
            "git@github.com:example/site.git",
        )
        with self.assertRaises(GitError):
            validate_repo_url("C:/private/repository")
        with self.assertRaises(GitError):
            validate_repo_url("file:///private/repository")

    def test_failed_repository_refresh_preserves_existing_clone(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "site"
            target.mkdir()
            (target / "index.html").write_text("working", encoding="utf-8")
            failure = SimpleNamespace(returncode=1, stderr="network failed", stdout="")

            with patch("webmanager.git_service.subprocess.run", return_value=failure):
                with self.assertRaises(GitError):
                    clone_repository("https://example.com/site.git", target)

            self.assertEqual(
                (target / "index.html").read_text(encoding="utf-8"),
                "working",
            )
            self.assertEqual(list(root.glob(".site.*")), [])

    def test_successful_repository_refresh_replaces_clone_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "site"
            target.mkdir()
            (target / "index.html").write_text("old", encoding="utf-8")

            def fake_clone(command, **_kwargs):
                staging = Path(command[-1])
                staging.mkdir()
                (staging / "index.html").write_text("new", encoding="utf-8")
                return SimpleNamespace(returncode=0, stderr="", stdout="")

            with patch("webmanager.git_service.subprocess.run", side_effect=fake_clone):
                clone_repository("https://example.com/site.git", target)

            self.assertEqual((target / "index.html").read_text(encoding="utf-8"), "new")
            self.assertEqual(list(root.glob(".site.*")), [])

    def test_port_allocator_avoids_database_and_os_collisions(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app(
                {
                    "TESTING": True,
                    "SECRET_KEY": "test",
                    "DATABASE": str(Path(directory) / "db.sqlite3"),
                    "REPOSITORY_ROOT": str(Path(directory) / "repositories"),
                    "NGINX_ROOT": str(Path(directory) / "nginx"),
                    "LOG_ROOT": str(Path(directory) / "logs"),
                }
            )
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            occupied_port = listener.getsockname()[1]
            try:
                with app.app_context():
                    port = allocate_port(get_db(), occupied_port, occupied_port + 5)
                    self.assertNotEqual(port, occupied_port)
            finally:
                listener.close()

    def test_managed_nginx_config_is_isolated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = build_site_config("Demo", root, "index.html", 8123, True)
            validate_site_config(config, root, 8123)
            self.assertIn("disable_symlinks on;", config)

            with self.assertRaises(NginxConfigError):
                validate_site_config(config.replace(root.resolve().as_posix(), "/etc"), root, 8123)
            with self.assertRaises(NginxConfigError):
                validate_site_config(config.replace("server {", "include /etc/nginx/nginx.conf;\nserver {"), root, 8123)
            with self.assertRaises(NginxConfigError):
                validate_site_config(config.replace("listen 8123;", "listen 9999;"), root, 8123)
            nested_guard = config.replace(
                "    disable_symlinks on;\n",
                "",
            ).replace(
                "    location / {\n",
                "    location / {\n        disable_symlinks on;\n",
            )
            with self.assertRaises(NginxConfigError):
                validate_site_config(nested_guard, root, 8123)

            main_config = build_main_config(root, root / "conf.d")
            self.assertIn(f'{root.as_posix()}/temp/client_body', main_config)

            gateway_config = build_main_config(
                root,
                root / "conf.d",
                8090,
                ("web.example", "control.example"),
                5000,
            )
            self.assertIn(
                "server_name web.example control.example;",
                gateway_config,
            )
            self.assertIn(
                "proxy_pass http://127.0.0.1:5000;",
                gateway_config,
            )
            self.assertIn(
                "listen 127.0.0.1:8090 default_server;",
                gateway_config,
            )


class SecurityRegressionTests(unittest.TestCase):
    """Regression tests for the security review. Reuses the app fixtures
    without re-running every WebManagerTestCase test."""

    setUp = WebManagerTestCase.setUp
    tearDown = WebManagerTestCase.tearDown
    csrf = WebManagerTestCase.csrf
    add_user = WebManagerTestCase.add_user
    login_user = WebManagerTestCase.login_user
    add_repository = WebManagerTestCase.add_repository
    add_site = WebManagerTestCase.add_site

    def test_config_editor_rejects_file_read_primitives(self):
        root = Path(self.temp_directory.name) / "cfg"
        root.mkdir()
        base = build_site_config(
            "Demo", root, "index.html", 43100, True, ["demo.webmanager.example"], 43099
        )
        attacks = [
            "try_files /$arg_file =404;",
            "try_files /${http_x_path} =404;",
            "return 200 $http_cookie;",
            "try_files /../../../etc/passwd =404;",
            "rewrite ^ /../secret.key break;",
            "ssi on;",
            "stub_status;",
        ]
        for attack in attacks:
            with self.subTest(attack=attack):
                config = base.replace(
                    "    disable_symlinks on;",
                    "    disable_symlinks on;\n    location /x { " + attack + " }",
                )
                with self.assertRaises(NginxConfigError):
                    validate_site_config(
                        config, root, 43100, ["demo.webmanager.example"], 43099
                    )
        safe = base.replace(
            "    disable_symlinks on;",
            "    disable_symlinks on;\n    location ~ ^/old/(.*)$ { return 301 $scheme://$host/new/$1; }",
        )
        validate_site_config(safe, root, 43100, ["demo.webmanager.example"], 43099)

    def test_config_editor_rejects_listen_parameters(self):
        root = Path(self.temp_directory.name) / "listen"
        root.mkdir()
        hostnames = ["demo.webmanager.example"]
        base = build_site_config("Demo", root, "index.html", 43100, True, hostnames, 43099)
        for parameters in ("default_server", "ssl", "proxy_protocol", "reuseport"):
            with self.subTest(parameters=parameters):
                config = base.replace(
                    "    listen 127.0.0.1:43099;",
                    f"    listen 127.0.0.1:43099 {parameters};",
                    1,
                )
                self.assertNotEqual(config, base)
                with self.assertRaises(NginxConfigError):
                    validate_site_config(config, root, 43100, hostnames, 43099)
        validate_site_config(base, root, 43100, hostnames, 43099)

    def test_generated_config_cannot_be_injected_through_site_name(self):
        root = Path(self.temp_directory.name) / "inject"
        root.mkdir()
        config = build_site_config(
            "Evil\n}\nserver { listen 80; root /; }\n#",
            root, "index.html", 43100, True, ["demo.webmanager.example"], 43099,
        )
        validate_site_config(config, root, 43100, ["demo.webmanager.example"], 43099)
        lines = config.splitlines()
        self.assertTrue(lines[0].startswith("# Managed by WebManager for Evil"))
        self.assertEqual(lines[1], "server {")

    def test_site_names_with_control_characters_are_rejected(self):
        user_id = self.add_user("alice")
        repository_root = Path(self.temp_directory.name) / "ctrl-repo"
        repository_root.mkdir()
        (repository_root / "index.html").write_text("hi", encoding="utf-8")
        repository_id = self.add_repository(user_id, repository_root / "x")
        self.login_user(user_id)
        response = self.client.post(
            f"/repositories/{repository_id}/deploy",
            data={
                "_csrf_token": self.csrf(),
                "multi_deploy": "1",
                "selected": "0",
                "folder_0": ".",
                "site_name_0": "Bad\nname",
            },
            follow_redirects=True,
        )
        self.assertIn(b"needs a name of 80 characters or fewer", response.data)
        with self.app.app_context():
            count = get_db().execute("SELECT COUNT(*) FROM sites").fetchone()[0]
        self.assertEqual(count, 0)

    def test_action_redirect_rejects_backslash_open_redirect(self):
        user_id = self.add_user("alice")
        root = Path(self.temp_directory.name) / "redir-repo" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        repository_id = self.add_repository(user_id, root)
        site_id = self.add_site(user_id, repository_id, root)
        self.login_user(user_id)
        for target in ("/\\evil.example", "//evil.example", "https://evil.example"):
            with self.subTest(target=target), patch(
                "webmanager.services.RuntimeManager.restart_site", return_value="nginx"
            ):
                response = self.client.post(
                    f"/sites/{site_id}/restart",
                    data={"_csrf_token": self.csrf(), "next": target},
                )
                self.assertEqual(response.headers["Location"], f"/sites/{site_id}")

    def test_config_editor_keeps_submitted_text_after_validation_error(self):
        user_id = self.add_user("alice")
        root = Path(self.temp_directory.name) / "keep-repo" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        repository_id = self.add_repository(user_id, root)
        site_id = self.add_site(user_id, repository_id, root)
        self.login_user(user_id)
        response = self.client.post(
            f"/sites/{site_id}/config",
            data={"_csrf_token": self.csrf(), "nginx_config": "server { my-unsaved-edit; }"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn(b"my-unsaved-edit", response.data)

    def test_deploy_rejects_hostname_already_used_by_another_sites_alias(self):
        user_id = self.add_user("alice")
        root = Path(self.temp_directory.name) / "alias-clash" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        repository_id = self.add_repository(user_id, root)
        site_id = self.add_site(user_id, repository_id, root)
        with self.app.app_context():
            database = get_db()
            other = database.execute(
                "INSERT INTO domains (name) VALUES ('other.example')"
            ).lastrowid
            database.execute(
                "INSERT INTO site_domain_aliases (site_id, domain_id, hostname_prefix) VALUES (?, ?, 'blog')",
                (site_id, other),
            )
            database.commit()
        self.login_user(user_id)
        with patch("webmanager.services.RuntimeManager.start_site", return_value="nginx"):
            response = self.client.post(
                f"/repositories/{repository_id}/deploy",
                data={
                    "_csrf_token": self.csrf(),
                    "multi_deploy": "1",
                    "selected": "0",
                    "folder_0": "public",
                    "site_name_0": "Blog",
                    "domain_id": str(other),
                    "hosting_mode": "subdomain",
                },
                follow_redirects=True,
            )
        self.assertIn(b"blog.other.example is already used by Demo", response.data)

    def test_builtin_static_server_hides_dotfiles(self):
        from http.server import ThreadingHTTPServer
        import threading
        from webmanager.site_server import StaticSiteHandler

        root = Path(self.temp_directory.name) / "static-root"
        (root / ".git").mkdir(parents=True)
        (root / ".git" / "config").write_text("[remote]", encoding="utf-8")
        (root / ".env").write_text("SECRET=1", encoding="utf-8")
        (root / "index.html").write_text("hello", encoding="utf-8")
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            lambda *a, **k: StaticSiteHandler(*a, directory=str(root), **k),
        )
        server.RequestHandlerClass.log_message = lambda *a, **k: None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            for path in ("/.git/config", "/.env", "/sub/../.env"):
                with self.subTest(path=path):
                    with self.assertRaises(urllib.error.HTTPError) as caught:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5)
                    self.assertEqual(caught.exception.code, 404)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as ok:
                self.assertEqual(ok.read(), b"hello")
        finally:
            server.shutdown()
            server.server_close()

    def test_clone_scrubs_credentials_from_saved_remote(self):
        import subprocess
        from webmanager.git_service import _scrub_remote_credentials

        repository = Path(self.temp_directory.name) / "scrub"
        repository.mkdir()
        subprocess.run(("git", "init", "-q", str(repository)), check=True)
        secret_url = "https://user:ghp_secret@github.com/example/repo.git"
        subprocess.run(
            ("git", "-C", str(repository), "remote", "add", "origin", secret_url),
            check=True,
        )
        _scrub_remote_credentials(repository, secret_url)
        saved = (repository / ".git" / "config").read_text(encoding="utf-8")
        self.assertNotIn("ghp_secret", saved)
        self.assertIn("https://github.com/example/repo.git", saved)

    def test_authenticated_pages_are_not_cached(self):
        user_id = self.add_user("alice")
        self.login_user(user_id)
        response = self.client.get("/")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn("Permissions-Policy", response.headers)

    def test_pending_source_update_counts_as_needing_attention(self):
        user_id = self.add_user("alice")
        root = Path(self.temp_directory.name) / "pending-repo" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        repository_id = self.add_repository(user_id, root)
        self.add_site(user_id, repository_id, root)
        with self.app.app_context():
            database = get_db()
            database.execute(
                "UPDATE repositories SET pending_commit = ? WHERE id = ?",
                ("a" * 40, repository_id),
            )
            database.commit()
        self.login_user(user_id)
        dashboard = self.client.get("/")
        self.assertIn(b"data-attention-count>1<", dashboard.data)
        self.assertIn(b"waiting for approval", dashboard.data)

    def test_analytics_page_scopes_sites_to_viewer(self):
        owner_id = self.add_user("alice")
        other_id = self.add_user("bob")
        admin_id = self.add_user("admin", is_admin=True)
        root = Path(self.temp_directory.name) / "analytics-repo" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        repository_id = self.add_repository(owner_id, root)
        self.add_site(owner_id, repository_id, root)
        log = Path(self.app.config["NGINX_ROOT"]) / "access.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        log.write_text(
            "".join(
                json.dumps({"time": now, "host": "demo.webmanager.example", "status": status,
                            "bytes": 100, "client": f"10.0.0.{i}", "uri": "/about"}) + "\n"
                for i, status in enumerate([200, 200, 404])
            ),
            encoding="utf-8",
        )

        self.login_user(owner_id)
        page = self.client.get("/analytics")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Demo", page.data)
        self.assertIn(b"<svg class=\"chart\"", page.data)
        self.assertIn(b"/about", page.data)

        self.login_user(other_id)
        page = self.client.get("/analytics")
        self.assertNotIn(b"demo.webmanager.example", page.data)

        self.login_user(admin_id)
        page = self.client.get("/analytics?site=1&days=7")
        self.assertIn(b"demo.webmanager.example", page.data)

    def test_aggregate_analytics_fills_every_day(self):
        from webmanager.analytics import aggregate_analytics
        log = Path(self.temp_directory.name) / "agg.log"
        log.write_text("", encoding="utf-8")
        data = aggregate_analytics(log, {1: ["a.example"]}, 7)
        self.assertEqual(len(data["daily"]), 7)
        self.assertEqual(data["requests"], 0)

    def test_system_page_shows_resources_and_update_checks(self):
        admin_id = self.add_user("admin", is_admin=True)
        self.login_user(admin_id)
        page = self.client.get("/admin/?section=updates")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Resource usage", page.data)
        self.assertIn(b"Hosted site updates", page.data)
        # A stale (never run) check is requested automatically.
        self.assertTrue(Path(self.app.config["PROGRAM_UPDATE_CHECK_REQUEST_FILE"]).exists())
        metrics = self.client.get("/admin/system/metrics")
        self.assertEqual(metrics.status_code, 200)
        self.assertIn("cpu_count", metrics.get_json())

    def test_system_metrics_are_admin_only(self):
        user_id = self.add_user("alice")
        self.login_user(user_id)
        self.assertEqual(self.client.get("/admin/system/metrics").status_code, 403)

    def test_check_all_sources_schedules_every_repository(self):
        admin_id = self.add_user("admin", is_admin=True)
        root = Path(self.temp_directory.name) / "check-all" / "public"
        root.mkdir(parents=True)
        repository_id = self.add_repository(admin_id, root)
        self.login_user(admin_id)
        with patch.object(self.app.extensions["repository_refresh_manager"], "refresh") as refresh:
            response = self.client.post(
                "/admin/sources/check-all", data={"_csrf_token": self.csrf()}
            )
        self.assertEqual(response.status_code, 303)
        with self.app.app_context():
            row = get_db().execute(
                "SELECT next_refresh_at FROM repositories WHERE id = ?", (repository_id,)
            ).fetchone()
        self.assertTrue(row["next_refresh_at"] or refresh.called)

    def test_hosted_404_uses_site_page_or_builtin_page(self):
        from http.server import ThreadingHTTPServer
        import threading
        from webmanager.site_server import StaticSiteHandler

        root = Path(self.temp_directory.name) / "hosted-404"
        root.mkdir()
        (root / "index.html").write_text("home", encoding="utf-8")
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            lambda *a, **k: StaticSiteHandler(*a, directory=str(root), **k),
        )
        server.RequestHandlerClass.log_message = lambda *a, **k: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/missing"
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(url, timeout=5)
            self.assertIn(b"Page not found", caught.exception.read())
            (root / "404.html").write_text("custom not found", encoding="utf-8")
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(url, timeout=5)
            self.assertEqual(caught.exception.read(), b"custom not found")
        finally:
            server.shutdown()
            server.server_close()

    def test_default_limits_block_extra_sources_and_sites(self):
        user_id = self.add_user("alice")
        root = Path(self.temp_directory.name) / "quota" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        first = self.add_repository(user_id, root)
        second_root = Path(self.temp_directory.name) / "quota2" / "public"
        second_root.mkdir(parents=True)
        self.add_repository(user_id, second_root)
        self.login_user(user_id)

        # Default: 2 sources. A third is refused before any clone happens.
        with patch("webmanager.deployments.clone_repository") as clone:
            response = self.client.post(
                "/repositories/inspect",
                data={"_csrf_token": self.csrf(), "repository_url": "https://github.com/a/b.git"},
                follow_redirects=True,
            )
        clone.assert_not_called()
        self.assertIn(b"limit of 2 sources", response.data)

        # Default: 3 sites. Deploying 4 folders at once is refused.
        data = {"_csrf_token": self.csrf(), "multi_deploy": "1"}
        for index in range(4):
            data.setdefault("selected", [])
            data["selected"].append(str(index))
            data[f"folder_{index}"] = "public"
            data[f"site_name_{index}"] = f"Site {index}"
        response = self.client.post(f"/repositories/{first}/deploy", data=data, follow_redirects=True)
        self.assertIn(b"you can add 3 more sites", response.data)
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT COUNT(*) FROM sites").fetchone()[0], 0)

    def test_two_requests_at_the_same_moment_cannot_pass_the_limit(self):
        # Both pass the first check (it only reads). The one that writes
        # second must notice the other's row and back out.
        user_id = self.add_user("alice")
        root = Path(self.temp_directory.name) / "race" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        repository_id = self.add_repository(user_id, root)
        with self.app.app_context():
            get_db().execute("UPDATE users SET max_sites = 1, max_sources = 1").connection.commit()
        self.add_site(user_id, repository_id, root)  # the other request's site, already saved
        self.login_user(user_id)

        with patch("webmanager.deployments.quotas.check", return_value=None), \
                patch("webmanager.deployments.clone_repository") as clone:
            response = self.client.post(
                f"/repositories/{repository_id}/deploy",
                data={"_csrf_token": self.csrf(), "folder": "public", "site_name": "Second"},
                follow_redirects=True,
            )
            self.assertIn(b"reached your limit of 1 site.", response.data)
            response = self.client.post(
                "/repositories/inspect",
                data={"_csrf_token": self.csrf(), "repository_url": "https://github.com/a/b.git"},
                follow_redirects=True,
            )
            self.assertIn(b"reached your limit of 1 source.", response.data)
        clone.assert_not_called()
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT COUNT(*) FROM sites").fetchone()[0], 1)
            self.assertEqual(get_db().execute("SELECT COUNT(*) FROM repositories").fetchone()[0], 1)

    def test_a_port_taken_a_moment_ago_is_said_in_plain_words(self):
        user_id = self.add_user("alice")
        root = Path(self.temp_directory.name) / "taken" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        repository_id = self.add_repository(user_id, root)
        self.add_site(user_id, repository_id, root, port=43100)
        self.login_user(user_id)
        with patch("webmanager.deployments.allocate_port", return_value=43100):
            response = self.client.post(
                f"/repositories/{repository_id}/deploy",
                data={"_csrf_token": self.csrf(), "folder": "public", "site_name": "Second"},
                follow_redirects=True,
            )
        self.assertIn(b"taken a moment ago", response.data)
        self.assertNotIn(b"UNIQUE constraint", response.data)

    def test_admin_can_change_default_and_personal_limits(self):
        admin_id = self.add_user("admin", is_admin=True)
        user_id = self.add_user("alice")
        self.login_user(admin_id)
        response = self.client.post(
            "/admin/limits",
            data={"_csrf_token": self.csrf(), "max_sites": "10", "max_sources": "0"},
            follow_redirects=True,
        )
        self.assertIn(b"10 sites and unlimited sources", response.data)
        self.client.post(
            f"/admin/users/{user_id}",
            data={"_csrf_token": self.csrf(), "is_active": "on", "max_sites": "1", "max_sources": ""},
        )
        from webmanager import quotas
        with self.app.app_context():
            database = get_db()
            self.assertEqual(quotas.limit_for(database, user_id, "sites"), 1)
            self.assertIsNone(quotas.limit_for(database, user_id, "sources"))
            self.assertIsNone(quotas.limit_for(database, admin_id, "sites"))

    def test_non_admin_cannot_change_limits(self):
        user_id = self.add_user("alice")
        self.login_user(user_id)
        response = self.client.post(
            "/admin/limits",
            data={"_csrf_token": self.csrf(), "max_sites": "999", "max_sources": "999"},
        )
        self.assertEqual(response.status_code, 403)

    def test_discarded_update_is_not_flagged_again(self):
        user_id = self.add_user("alice")
        root = Path(self.temp_directory.name) / "dismiss" / "public"
        root.mkdir(parents=True)
        repository_id = self.add_repository(user_id, root)
        with self.app.app_context():
            database = get_db()
            database.execute(
                "UPDATE repositories SET pending_commit = ?, pending_path = NULL WHERE id = ?",
                ("b" * 40, repository_id),
            )
            database.commit()
        result = self.app.extensions["repository_refresh_manager"].discard_pending(repository_id)
        self.assertEqual(result.status, "discarded")
        with self.app.app_context():
            row = get_db().execute(
                "SELECT dismissed_commit, pending_commit FROM repositories WHERE id = ?",
                (repository_id,),
            ).fetchone()
        self.assertEqual(row["dismissed_commit"], "b" * 40)
        self.assertIsNone(row["pending_commit"])

    def test_oversized_repository_is_rejected(self):
        from webmanager.git_service import _tree_size
        folder = Path(self.temp_directory.name) / "big"
        folder.mkdir()
        (folder / "blob.bin").write_bytes(b"x" * 4096)
        self.assertGreater(_tree_size(folder, 1024), 1024)
        self.assertEqual(_tree_size(folder, 10**9), 4096)

    def test_failed_clone_does_not_leave_a_broken_source(self):
        user_id = self.add_user("alice")
        self.login_user(user_id)
        with patch("webmanager.deployments.clone_repository", side_effect=GitError("Authentication failed.")):
            response = self.client.post(
                "/repositories/inspect",
                data={"_csrf_token": self.csrf(), "repository_url": "https://github.com/a/private.git"},
                follow_redirects=True,
            )
        self.assertIn(b"Could not clone https://github.com/a/private.git", response.data)
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT COUNT(*) FROM repositories").fetchone()[0], 0)

    LEGACY_CONFIG = '# Managed by WebManager for Demo\nserver {\n    listen 127.0.0.1:8100;\n    listen [::1]:8100;\n    listen 127.0.0.1:8090;\n    listen [::1]:8090;\n    server_name demo.example;\n\n    root "/srv/site";\n    index index.html;\n    disable_symlinks on;\n\n    location / {\n        try_files $uri $uri/ @webmanager_not_found;\n    }\n\n    location ~ /\\. {\n        deny all;\n    }\n\n    location @webmanager_not_found {\n        default_type text/html;\n        return 404 \'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>404 Not Found</title><style>body{margin:0;background:#0d1117;color:#f0f6fc;font:16px system-ui;display:grid;min-height:100vh;place-items:center}main{max-width:560px;padding:32px;text-align:center}h1{font-size:72px;margin:0;color:#58a6ff}p{color:#8b949e}a{color:#58a6ff}</style><main><h1>404</h1><h2>Page not found</h2><p>The requested file does not exist on this site.</p><a href="/">Return to the home page</a></main></html>\';\n    }\n\n\n    add_header X-Content-Type-Options "nosniff" always;\n    add_header Referrer-Policy "strict-origin-when-cross-origin" always;\n}\n'

    def test_gateway_default_page_is_friendly_and_hides_version(self):
        from webmanager.nginx import NO_SITE_PAGE
        config = build_main_config(Path("/tmp/x"), Path("/tmp/x/conf.d"), 8090)
        self.assertIn("server_tokens off;", config)
        self.assertIn("No site here", config)
        self.assertNotIn("return 404;", config)
        self.assertNotIn("'", NO_SITE_PAGE)

    def test_legacy_generated_configs_get_new_404_pages(self):
        from webmanager.nginx import upgrade_legacy_site_config
        upgraded = upgrade_legacy_site_config(self.LEGACY_CONFIG)
        self.assertIn("error_page 404 /404.html;", upgraded)
        self.assertIn("Page not found", upgraded)
        self.assertNotIn("deny all;", upgraded)
        validate_site_config(upgraded, "/srv/site", 8100, ["demo.example"], 8090)
        self.assertEqual(upgrade_legacy_site_config(upgraded), upgraded)
        custom = "# my own config\nserver { }"
        self.assertEqual(upgrade_legacy_site_config(custom), custom)

    def test_stopped_site_addresses_show_temporarily_unavailable_page(self):
        user_id = self.add_user("alice")
        root = Path(self.temp_directory.name) / "paused-site" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        repository_id = self.add_repository(user_id, root)
        site_id = self.add_site(user_id, repository_id, root, status="stopped")
        runtime = self.app.extensions["runtime_manager"]
        conf_dir = Path(self.app.config["NGINX_ROOT"]) / "conf.d"
        with self.app.app_context():
            runtime.sync_nginx_configs()
            paused = list(conf_dir.glob("*.paused.conf"))
            self.assertEqual(len(paused), 1)
            text = paused[0].read_text(encoding="utf-8")
            self.assertIn("Site temporarily unavailable", text)
            self.assertIn("return 503", text)
            # Once the site runs again the placeholder is removed.
            get_db().execute("UPDATE sites SET status = 'running' WHERE id = ?", (site_id,))
            get_db().commit()
            runtime.sync_nginx_configs()
        self.assertEqual(list(conf_dir.glob("*.paused.conf")), [])
        self.assertEqual(len(list(conf_dir.glob("*.conf"))), 1)

    def test_paused_config_rejects_unsafe_hostnames(self):
        from webmanager.nginx import build_paused_site_config
        with self.assertRaises(NginxConfigError):
            build_paused_site_config(["evil.example; include /etc/passwd"], 8090)
        self.assertEqual(build_paused_site_config([], 8090), "")

    def test_settings_refuse_a_subdomain_used_by_another_site(self):
        user_id = self.add_user("alice")
        root = Path(self.temp_directory.name) / "slug-clash" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        repository_id = self.add_repository(user_id, root)
        first = self.add_site(user_id, repository_id, root, port=43101)
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE sites SET slug = 'taken' WHERE id = ?", (first,))
            database.commit()
        second = self.add_site(user_id, repository_id, root, port=43102)
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE sites SET slug = 'mine' WHERE id = ?", (second,))
            database.commit()
        self.login_user(user_id)
        response = self.client.post(
            f"/sites/{second}/settings",
            data={"_csrf_token": self.csrf(), "name": "Mine", "slug": "taken", "folder": "public", "port": "43102"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn(b"already used by", response.data)
        with self.app.app_context():
            slug = get_db().execute("SELECT slug FROM sites WHERE id = ?", (second,)).fetchone()[0]
        self.assertEqual(slug, "mine")

    def test_repository_urls_cannot_target_this_server_or_metadata(self):
        from webmanager.git_service import check_repository_host
        for url in (
            "http://127.0.0.1:5000/x.git",
            "https://localhost/x.git",
            "http://169.254.169.254/latest/meta-data",
            "http://[::1]/x.git",
            "git@127.0.0.1:me/x.git",
            "http://0.0.0.0/x.git",
        ):
            with self.subTest(url=url), self.assertRaises(GitError):
                check_repository_host(url)
        # Private addresses only when a super admin listed the LAN Git server.
        with self.assertRaises(GitError):
            check_repository_host("http://192.168.1.10/me/site.git")
        check_repository_host("http://192.168.1.10/me/site.git", "192.168.1.10")

    def test_non_admin_cannot_connect_internal_repository(self):
        user_id = self.add_user("alice")
        self.login_user(user_id)
        with patch("webmanager.deployments.clone_repository") as clone:
            response = self.client.post(
                "/repositories/inspect",
                data={"_csrf_token": self.csrf(), "repository_url": "http://127.0.0.1:5000/x.git"},
                follow_redirects=True,
            )
        clone.assert_not_called()
        self.assertIn(b"points at this server", response.data)

    def test_check_now_has_a_short_cooldown(self):
        user_id = self.add_user("alice")
        root = Path(self.temp_directory.name) / "cooldown" / "public"
        root.mkdir(parents=True)
        repository_id = self.add_repository(user_id, root)
        with self.app.app_context():
            get_db().execute("UPDATE repositories SET last_checked_at = CURRENT_TIMESTAMP WHERE id = ?", (repository_id,))
            get_db().commit()
        self.login_user(user_id)
        with patch.object(self.app.extensions["repository_refresh_manager"], "refresh") as refresh:
            response = self.client.post(
                f"/repositories/{repository_id}/refresh",
                data={"_csrf_token": self.csrf()},
                follow_redirects=True,
            )
        refresh.assert_not_called()
        self.assertIn(b"Checked a moment ago", response.data)


if __name__ == "__main__":
    unittest.main()


class SignInReturnsToThePageTests(unittest.TestCase):
    setUp = WebManagerTestCase.setUp
    tearDown = WebManagerTestCase.tearDown

    def test_the_sign_in_page_brings_you_back_with_the_query(self):
        response = self.client.get("/admin/?section=updates")
        self.assertEqual(response.status_code, 302)
        self.assertIn("next=/admin/?section%3Dupdates", response.headers["Location"])
