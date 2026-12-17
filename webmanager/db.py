import sqlite3

import click
from flask import current_app, g


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
    password_hash TEXT NOT NULL,
    google_sub TEXT,
    email TEXT COLLATE NOCASE,
    display_name TEXT,
    picture_url TEXT,
    auth_provider TEXT NOT NULL DEFAULT 'legacy',
    is_admin INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1,
    last_login_at TEXT,
    max_sites INTEGER,
    max_sources INTEGER,
    max_apps INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    description TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS permissions (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_groups (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, group_id)
);

CREATE TABLE IF NOT EXISTS group_permissions (
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    permission_code TEXT NOT NULL REFERENCES permissions(code) ON DELETE CASCADE,
    PRIMARY KEY (group_id, permission_code)
);

CREATE TABLE IF NOT EXISTS pools (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    description TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS domains (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS domains_one_default_uq
ON domains(is_default) WHERE is_default = 1;

CREATE TABLE IF NOT EXISTS blocked_domains (
    name TEXT PRIMARY KEY COLLATE NOCASE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dashboard_domains (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    is_primary INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS dashboard_domains_one_primary_uq
ON dashboard_domains(is_primary) WHERE is_primary = 1;

CREATE TABLE IF NOT EXISTS repositories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    branch TEXT,
    local_path TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ready',
    error TEXT,
    auto_refresh_minutes INTEGER,
    next_refresh_at TEXT,
    last_refreshed_at TEXT,
    last_checked_at TEXT,
    last_update_at TEXT,
    update_state TEXT NOT NULL DEFAULT 'idle',
    update_error TEXT,
    update_mode TEXT NOT NULL DEFAULT 'approval',
    current_commit TEXT,
    pending_path TEXT,
    pending_commit TEXT,
    pending_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS repositories_user_id_idx ON repositories(user_id);

CREATE TABLE IF NOT EXISTS sites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    repository_id INTEGER NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
    domain_id INTEGER REFERENCES domains(id) ON DELETE RESTRICT,
    use_domain_root INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL,
    slug TEXT NOT NULL,
    folder TEXT NOT NULL,
    document_root TEXT NOT NULL,
    index_file TEXT NOT NULL,
    port INTEGER NOT NULL UNIQUE,
    spa_fallback INTEGER NOT NULL DEFAULT 1,
    nginx_config TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'stopped',
    runtime_backend TEXT,
    runtime_pid INTEGER,
    last_error TEXT,
    kind TEXT NOT NULL DEFAULT 'static',
    app_env TEXT,
    app_memory_mb INTEGER,
    app_cpus REAL,
    app_pids INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, slug)
);

CREATE INDEX IF NOT EXISTS sites_user_id_idx ON sites(user_id);

CREATE TABLE IF NOT EXISTS site_domain_aliases (
    site_id INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
    domain_id INTEGER NOT NULL REFERENCES domains(id) ON DELETE RESTRICT,
    use_domain_root INTEGER NOT NULL DEFAULT 0,
    hostname_prefix TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (site_id, domain_id)
);

CREATE INDEX IF NOT EXISTS site_domain_aliases_domain_id_idx
ON site_domain_aliases(domain_id);

CREATE TABLE IF NOT EXISTS pool_sites (
    pool_id INTEGER NOT NULL REFERENCES pools(id) ON DELETE CASCADE,
    site_id INTEGER NOT NULL UNIQUE REFERENCES sites(id) ON DELETE CASCADE,
    PRIMARY KEY (pool_id, site_id)
);

CREATE TABLE IF NOT EXISTS pool_acl (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pool_id INTEGER NOT NULL REFERENCES pools(id) ON DELETE CASCADE,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    group_id INTEGER REFERENCES groups(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK(role IN ('viewer', 'operator')),
    CHECK((user_id IS NOT NULL) != (group_id IS NOT NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS pool_acl_user_uq
ON pool_acl(pool_id, user_id) WHERE user_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS pool_acl_group_uq
ON pool_acl(pool_id, group_id) WHERE group_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS site_acl (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_id INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    group_id INTEGER REFERENCES groups(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK(role IN ('viewer', 'operator')),
    CHECK((user_id IS NOT NULL) != (group_id IS NOT NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS site_acl_user_uq
ON site_acl(site_id, user_id) WHERE user_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS site_acl_group_uq
ON site_acl(site_id, group_id) WHERE group_id IS NOT NULL;

-- Who did what, and what WebManager did by itself (user_id NULL).
CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    user_id INTEGER,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT,
    path TEXT,
    ok INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS activity_created_idx ON activity(created_at);

-- One row per site per day: how many times the watchdog looked, and how many
-- of those found the site not answering.
CREATE TABLE IF NOT EXISTS site_uptime (
    site_id INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    checks INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (site_id, day)
);
"""


def get_setting(database, key, default=None):
    row = database.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row is not None else default


def set_setting(database, key, value):
    """Store (or with None, remove) a setting. The caller commits."""
    if value is None:
        database.execute("DELETE FROM app_settings WHERE key = ?", (key,))
    else:
        database.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(
            current_app.config["DATABASE"],
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def close_db(_error=None):
    database = g.pop("db", None)
    if database is not None:
        database.close()


def init_db():
    database = get_db()
    migrate_structure(database, local_defaults=True)
    database.commit()


def migrate_structure(database, local_defaults=False):
    """Bring a database's tables, columns, indexes and built-in permissions up
    to this version.

    With local_defaults=False (what a replica runs on a snapshot from a
    primary that may be on another version) nothing specific to this server is
    written: no default domain from WEBMANAGER_SITE_BASE_DOMAIN, no dashboard
    domain from the Google redirect address, and nobody is promoted to admin.
    """
    database.executescript(SCHEMA)
    _migrate_users(database)
    from . import plans

    plans.ensure_table(database)
    plans.seed(database)
    _migrate_repositories(database)
    _migrate_domain_owners(database)
    _migrate_domain_access(database)
    from . import github

    github.ensure_columns(database)
    from . import sharing

    sharing.ensure_tables(database)
    from . import accounts

    accounts.ensure_columns(database)
    from . import cloudflare

    cloudflare.ensure_tables(database)
    from . import feedback

    feedback.ensure_tables(database)
    from . import mcp_oauth

    mcp_oauth.ensure_tables(database)
    if local_defaults:
        _migrate_domains(database)
        _migrate_dashboard_domains(database)
    _migrate_sites(database)
    _migrate_site_domain_aliases(database)
    _seed_permissions(database)
    if local_defaults:
        _ensure_initial_admin(database)


def _migrate_users(database):
    columns = {
        row["name"]
        for row in database.execute("PRAGMA table_info(users)").fetchall()
    }
    additions = {
        "google_sub": "TEXT",
        "email": "TEXT COLLATE NOCASE",
        "display_name": "TEXT",
        "picture_url": "TEXT",
        "auth_provider": "TEXT NOT NULL DEFAULT 'legacy'",
        "is_admin": "INTEGER NOT NULL DEFAULT 0",
        "is_active": "INTEGER NOT NULL DEFAULT 1",
        "last_login_at": "TEXT",
        "max_sites": "INTEGER",
        "max_sources": "INTEGER",
        "max_apps": "INTEGER",
        # When the person saw the getting-started guide (/welcome).
        "welcomed_at": "TEXT",
    }
    for column, definition in additions.items():
        if column not in columns:
            database.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")
            if column == "welcomed_at":
                # Everyone who uses WebManager today has found their way
                # already: only people who sign up from now on see the guide.
                database.execute("UPDATE users SET welcomed_at = CURRENT_TIMESTAMP")

    database.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS users_google_sub_uq
        ON users(google_sub) WHERE google_sub IS NOT NULL
        """
    )
    database.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS users_email_uq
        ON users(email COLLATE NOCASE) WHERE email IS NOT NULL
        """
    )


def _seed_permissions(database):
    permissions = (
        (
            "resources.view_all",
            "View all resources",
            "View every user's repositories and sites.",
        ),
        (
            "resources.manage_all",
            "Manage all resources",
            "Start, stop, edit, refresh, schedule, and delete any user's resources.",
        ),
        (
            "users.manage",
            "Manage users",
            "Activate users and assign their group memberships.",
        ),
        (
            "groups.manage",
            "Manage groups",
            "Create, edit, and delete permission groups.",
        ),
        (
            "access.manage",
            "Manage pools and access",
            "Create resource pools and grant users or groups access to sites.",
        ),
        (
            "apps.host",
            "Host apps",
            "Deploy apps that run their own server code in containers on this server.",
        ),
        (
            "feedback.manage",
            "Answer feedback",
            "Read everyone's feedback, reply to it and set its status.",
        ),
    )
    database.executemany(
        """
        INSERT INTO permissions (code, name, description)
        VALUES (?, ?, ?)
        ON CONFLICT(code) DO UPDATE SET
            name = excluded.name,
            description = excluded.description
        """,
        permissions,
    )


def _migrate_sites(database):
    columns = {
        row["name"]
        for row in database.execute("PRAGMA table_info(sites)").fetchall()
    }
    if "domain_id" not in columns:
        database.execute(
            "ALTER TABLE sites ADD COLUMN domain_id INTEGER REFERENCES domains(id)"
        )
    if "use_domain_root" not in columns:
        database.execute(
            "ALTER TABLE sites ADD COLUMN use_domain_root INTEGER NOT NULL DEFAULT 0"
        )
    for column, definition in {
        "kind": "TEXT NOT NULL DEFAULT 'static'",
        "app_env": "TEXT",
        "app_memory_mb": "INTEGER",
        "app_cpus": "REAL",
        "app_pids": "INTEGER",
    }.items():
        if column not in columns:
            database.execute(f"ALTER TABLE sites ADD COLUMN {column} {definition}")
    database.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS sites_domain_root_uq
        ON sites(domain_id) WHERE use_domain_root = 1 AND domain_id IS NOT NULL
        """
    )
    # Only a shared domain: never someone's own.
    default = database.execute(
        "SELECT id FROM domains WHERE owner_user_id IS NULL ORDER BY is_default DESC, id LIMIT 1"
    ).fetchone()
    if default is not None:
        database.execute(
            "UPDATE sites SET domain_id = ? WHERE domain_id IS NULL",
            (default["id"],),
        )

    used_slugs = set()
    sites = database.execute("SELECT id, slug FROM sites ORDER BY id").fetchall()
    for site in sites:
        base = site["slug"] or "site"
        slug = base
        suffix = 2
        while slug in used_slugs:
            suffix_text = f"-{suffix}"
            slug = f"{base[:48 - len(suffix_text)]}{suffix_text}"
            suffix += 1
        if slug != site["slug"]:
            database.execute(
                "UPDATE sites SET slug = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (slug, site["id"]),
            )
        used_slugs.add(slug)
    database.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS sites_slug_uq ON sites(slug)"
    )


def _migrate_site_domain_aliases(database):
    database.execute(
        """
        CREATE TABLE IF NOT EXISTS site_domain_aliases (
            site_id INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
            domain_id INTEGER NOT NULL REFERENCES domains(id) ON DELETE RESTRICT,
            use_domain_root INTEGER NOT NULL DEFAULT 0,
            hostname_prefix TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (site_id, domain_id)
        )
        """
    )
    columns = {
        row["name"]
        for row in database.execute(
            "PRAGMA table_info(site_domain_aliases)"
        ).fetchall()
    }
    if "hostname_prefix" not in columns:
        database.execute(
            "ALTER TABLE site_domain_aliases ADD COLUMN hostname_prefix TEXT"
        )
    database.execute(
        """
        CREATE INDEX IF NOT EXISTS site_domain_aliases_domain_id_idx
        ON site_domain_aliases(domain_id)
        """
    )


def _migrate_domain_owners(database):
    """2.1.0: a domain can belong to one account (NULL = shared, as every
    domain was before) and must be proved with a DNS record before use.
    No foreign key: deleting the account must never turn its domains shared;
    own_domains.release_account() removes them first."""
    columns = {row["name"] for row in database.execute("PRAGMA table_info(domains)").fetchall()}
    for column, definition in (("owner_user_id", "INTEGER"),
                               ("verify_token", "TEXT"), ("verified_at", "TEXT"),
                               # 2.12: what the last failed check said (shown on the domain).
                               ("verify_error", "TEXT"), ("verify_checked_at", "TEXT")):
        if column not in columns:
            database.execute(f"ALTER TABLE domains ADD COLUMN {column} {definition}")
    database.execute("CREATE INDEX IF NOT EXISTS domains_owner_idx ON domains(owner_user_id)")


def _migrate_domain_access(database):
    """2.10: who may use each shared domain. 'everyone' (what every existing
    domain gets, today's behaviour), 'admins' (super admins only) or 'chosen'
    (the administrators' teams and people listed in domain_access)."""
    columns = {row["name"] for row in database.execute("PRAGMA table_info(domains)").fetchall()}
    if "access" not in columns:
        database.execute("ALTER TABLE domains ADD COLUMN access TEXT NOT NULL DEFAULT 'everyone'")
    database.execute(
        """
        CREATE TABLE IF NOT EXISTS domain_access (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            domain_id INTEGER NOT NULL REFERENCES domains(id) ON DELETE CASCADE,
            group_id INTEGER REFERENCES groups(id) ON DELETE CASCADE,
            user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            CHECK((group_id IS NOT NULL) != (user_id IS NOT NULL))
        )
        """
    )
    database.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS domain_access_group_uq ON domain_access(domain_id, group_id) "
        "WHERE group_id IS NOT NULL"
    )
    database.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS domain_access_user_uq ON domain_access(domain_id, user_id) "
        "WHERE user_id IS NOT NULL"
    )


def _migrate_domains(database):
    initialized = database.execute(
        "SELECT value FROM app_settings WHERE key = 'domain_defaults_initialized'"
    ).fetchone()
    if initialized is not None:
        return

    configured = current_app.config.get("SITE_BASE_DOMAIN", "")
    has_domains = database.execute("SELECT 1 FROM domains LIMIT 1").fetchone()
    if configured and has_domains is None:
        database.execute(
            "INSERT INTO domains (name, is_default) VALUES (?, 1)",
            (configured,),
        )
    has_default = database.execute(
        "SELECT 1 FROM domains WHERE is_default = 1 LIMIT 1"
    ).fetchone()
    if has_default is None:
        blocked = {
            row["name"]
            for row in database.execute("SELECT name FROM blocked_domains").fetchall()
        }
        first = next(
            (
                row
                for row in database.execute(
                    "SELECT id, name FROM domains WHERE owner_user_id IS NULL ORDER BY id"
                ).fetchall()
                if not any(
                    row["name"] == denied
                    or row["name"].endswith(f".{denied}")
                    for denied in blocked
                )
            ),
            None,
        )
        if first:
            database.execute(
                "UPDATE domains SET is_default = 1 WHERE id = ?",
                (first["id"],),
            )
    database.execute(
        """
        INSERT OR REPLACE INTO app_settings (key, value)
        VALUES ('domain_defaults_initialized', '1')
        """
    )


def _migrate_dashboard_domains(database):
    if database.execute("SELECT 1 FROM dashboard_domains LIMIT 1").fetchone():
        return
    from urllib.parse import urlsplit

    hostname = (
        urlsplit(current_app.config.get("GOOGLE_REDIRECT_URI", "")).hostname or ""
    ).lower()
    if hostname:
        database.execute(
            "INSERT INTO dashboard_domains (name, is_primary) VALUES (?, 1)",
            (hostname,),
        )


def _ensure_initial_admin(database):
    has_admin = database.execute(
        "SELECT 1 FROM users WHERE is_admin = 1 LIMIT 1"
    ).fetchone()
    if has_admin is not None:
        return
    first_user = database.execute(
        "SELECT id FROM users ORDER BY id LIMIT 1"
    ).fetchone()
    if first_user is not None:
        database.execute(
            "UPDATE users SET is_admin = 1, is_active = 1 WHERE id = ?",
            (first_user["id"],),
        )


def _migrate_repositories(database):
    columns = {
        row["name"]
        for row in database.execute("PRAGMA table_info(repositories)").fetchall()
    }
    additions = {
        "auto_refresh_minutes": "INTEGER",
        "next_refresh_at": "TEXT",
        "last_refreshed_at": "TEXT",
        "last_checked_at": "TEXT",
        "last_update_at": "TEXT",
        "update_state": "TEXT NOT NULL DEFAULT 'idle'",
        "update_error": "TEXT",
        "update_mode": "TEXT NOT NULL DEFAULT 'approval'",
        "current_commit": "TEXT",
        "pending_path": "TEXT",
        "pending_commit": "TEXT",
        "pending_at": "TEXT",
        "dismissed_commit": "TEXT",
        # Secret part of the URL a Git host calls to deploy on push.
        "hook_token": "TEXT",
    }
    for column, definition in additions.items():
        if column not in columns:
            database.execute(
                f"ALTER TABLE repositories ADD COLUMN {column} {definition}"
            )

    database.execute(
        """
        CREATE INDEX IF NOT EXISTS repositories_next_refresh_idx
        ON repositories(next_refresh_at)
        WHERE auto_refresh_minutes IS NOT NULL
        """
    )
    # Update checks are always on. Repositories that previously had checks
    # turned off get the default notify-only interval.
    database.execute(
        """
        UPDATE repositories
        SET auto_refresh_minutes = 15, update_mode = 'approval',
            next_refresh_at = COALESCE(next_refresh_at, CURRENT_TIMESTAMP)
        WHERE auto_refresh_minutes IS NULL
        """
    )
    database.execute(
        """
        UPDATE repositories
        SET update_state = 'failed',
            update_error = COALESCE(
                update_error,
                'The previous update operation was interrupted by a WebManager restart.'
            )
        WHERE update_state IN ('checking', 'updating')
        """
    )


@click.command("init-db")
def init_db_command():
    init_db()
    click.echo("Initialized the database.")


def init_app(app):
    app.teardown_appcontext(close_db)
    app.cli.add_command(init_db_command)
