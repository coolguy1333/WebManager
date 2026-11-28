"""Plans: named levels (Starter, Basic, Advanced…) that set how many sites,
apps and Git sources a person may have, whether they may host apps, and the
most memory and CPU they may give one app, and whether they may add their own
domains (and how many). Left blank (stored as 0) those two
follow the server's settings, WEBMANAGER_APP_MAX_MEMORY_MB and
WEBMANAGER_APP_MAX_CPUS; nothing ever goes past what the machine has.

Everyone who isn't a super admin is on a plan: the one chosen for them, or
else the default plan. A person can still have custom limits that override
their plan's (People & access → a person → Custom limits). As everywhere in
WebManager, a limit of 0 means unlimited. Super admins are never limited.
"""

DEFAULT_PLAN_SETTING = "default_plan_id"
MAX_LIMIT = 10_000
NAME_MAX = 40


def ensure_table(database):
    database.execute(
        """
        CREATE TABLE IF NOT EXISTS plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            max_sites INTEGER NOT NULL DEFAULT 0,
            max_apps INTEGER NOT NULL DEFAULT 0,
            max_sources INTEGER NOT NULL DEFAULT 0,
            can_host_apps INTEGER NOT NULL DEFAULT 0,
            position INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    plan_columns = {row["name"] for row in database.execute("PRAGMA table_info(plans)").fetchall()}
    added = False
    for column, definition in (("max_app_memory_mb", "INTEGER NOT NULL DEFAULT 0"),
                               ("max_app_cpus", "REAL NOT NULL DEFAULT 0")):
        if column not in plan_columns:
            database.execute(f"ALTER TABLE plans ADD COLUMN {column} {definition}")
            added = True
    if added:
        # Upgrading: existing plans get today's server-wide caps, so no app's
        # limits change.
        memory, cpus = _server_app_caps()
        database.execute("UPDATE plans SET max_app_memory_mb = ?, max_app_cpus = ?", (memory, cpus))
    # Own domains (2.1.0). Existing plans don't get them: nothing changes on upgrade.
    for column in ("can_add_domains", "max_domains"):
        if column not in plan_columns:
            database.execute(f"ALTER TABLE plans ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
    columns = {row["name"] for row in database.execute("PRAGMA table_info(users)").fetchall()}
    if "plan_id" not in columns:
        database.execute("ALTER TABLE users ADD COLUMN plan_id INTEGER REFERENCES plans(id) ON DELETE SET NULL")
    # A person's own per-app caps (NULL = their plan's).
    for column, definition in (("app_max_memory_mb", "INTEGER"), ("app_max_cpus", "REAL"),
                               ("can_add_domains", "INTEGER"), ("max_domains", "INTEGER")):
        if column not in columns:
            database.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")


def seed(database):
    """The first time: Starter, Basic (today's default limits, so nobody's
    limits change) and Advanced, with Basic the default."""
    if database.execute("SELECT 1 FROM plans LIMIT 1").fetchone():
        return
    from .quotas import get_defaults

    defaults = get_defaults(database)
    # Per-app memory and CPU left blank (0): they follow the server's settings.
    # Advanced may also add up to 3 of its own domains.
    rows = (
        ("Starter", 1, 1, 1, 0, 1, 0, 0, 0, 0),
        ("Basic", defaults["sites"], defaults["apps"], defaults["sources"], 0, 2, 0, 0, 0, 0),
        ("Advanced", 20, 5, 10, 1, 3, 0, 0, 1, 3),
    )
    database.executemany(
        """
        INSERT INTO plans (name, max_sites, max_apps, max_sources, can_host_apps, position,
                           max_app_memory_mb, max_app_cpus, can_add_domains, max_domains)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    basic = database.execute("SELECT id FROM plans WHERE name = 'Basic'").fetchone()
    database.execute(
        """
        INSERT INTO app_settings (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO NOTHING
        """,
        (DEFAULT_PLAN_SETTING, str(basic["id"])),
    )


def _server_app_caps() -> tuple[int, float]:
    """The server-wide per-app caps (WEBMANAGER_APP_MAX_MEMORY_MB/_CPUS)."""
    from flask import current_app, has_app_context

    from .app_limits import DEFAULT_OWNER_MAX_CPUS, DEFAULT_OWNER_MAX_MEMORY_MB

    config = current_app.config if has_app_context() else {}
    return (int(config.get("APP_MAX_MEMORY_MB") or DEFAULT_OWNER_MAX_MEMORY_MB),
            float(config.get("APP_MAX_CPUS") or DEFAULT_OWNER_MAX_CPUS))


def all_plans(database):
    return database.execute(
        """
        SELECT plans.*, (
            SELECT COUNT(*) FROM users
            WHERE users.is_admin = 0 AND (
                users.plan_id = plans.id
                OR (users.plan_id IS NULL AND plans.id = (
                    SELECT CAST(value AS INTEGER) FROM app_settings WHERE key = ?))
            )
        ) AS people
        FROM plans ORDER BY position, name COLLATE NOCASE
        """,
        (DEFAULT_PLAN_SETTING,),
    ).fetchall()


def default_plan_id(database):
    row = database.execute("SELECT value FROM app_settings WHERE key = ?", (DEFAULT_PLAN_SETTING,)).fetchone()
    try:
        plan_id = int(row["value"]) if row else None
    except (TypeError, ValueError):
        plan_id = None
    if plan_id is not None and database.execute("SELECT 1 FROM plans WHERE id = ?", (plan_id,)).fetchone():
        return plan_id
    first = database.execute("SELECT id FROM plans ORDER BY position, id LIMIT 1").fetchone()
    return first["id"] if first else None


def set_default(database, plan_id: int):
    database.execute(
        """
        INSERT INTO app_settings (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (DEFAULT_PLAN_SETTING, str(plan_id)),
    )


def plan_for(database, user) -> "dict | None":
    """The plan a person is on (theirs, else the default), or None if there
    are no plans at all."""
    plan_id = None
    try:
        plan_id = user["plan_id"]
    except (IndexError, KeyError):
        row = database.execute("SELECT plan_id FROM users WHERE id = ?", (user["id"],)).fetchone()
        plan_id = row["plan_id"] if row else None
    row = None
    if plan_id is not None:
        row = database.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        default = default_plan_id(database)
        row = database.execute("SELECT * FROM plans WHERE id = ?", (default,)).fetchone() if default else None
    return row


def parse(form) -> dict:
    """A plan from a form. Raises ValueError with a message."""
    name = " ".join((form.get("name") or "").split())
    if not name or len(name) > NAME_MAX:
        raise ValueError(f"Give the plan a name of up to {NAME_MAX} characters.")
    values = {"name": name, "can_host_apps": 1 if form.get("can_host_apps") == "1" else 0}
    for field, label in (("max_sites", "Sites"), ("max_apps", "Apps"), ("max_sources", "Git sources")):
        raw = (form.get(field) or "0").strip()
        try:
            number = int(raw)
        except ValueError:
            raise ValueError(f"{label}: enter a whole number (0 means unlimited).") from None
        if not 0 <= number <= MAX_LIMIT:
            raise ValueError(f"{label}: must be between 0 and {MAX_LIMIT} (0 means unlimited).")
        values[field] = number
    values.update(parse_app_caps(form, allow_blank=False))
    values["can_add_domains"] = 1 if form.get("can_add_domains") == "1" else 0
    values["max_domains"] = parse_domain_limit(form.get("max_domains"), allow_blank=False)
    return values


def parse_domain_limit(raw, allow_blank: bool):
    """Most own domains (0 = unlimited). Blank: 0 for a plan, None (the
    plan's) for a person. Raises ValueError."""
    raw = (raw or "").strip()
    if raw == "":
        return None if allow_blank else 0
    try:
        number = int(raw)
    except ValueError:
        raise ValueError("Own domains: enter a whole number (0 means unlimited).") from None
    if not 0 <= number <= MAX_LIMIT:
        raise ValueError(f"Own domains: must be between 0 and {MAX_LIMIT} (0 means unlimited).")
    return number


def parse_app_caps(form, allow_blank: bool) -> dict:
    """Memory (MB) and CPUs one app may get. For a plan (allow_blank False)
    blank or 0 means the server's setting (stored as 0). For a person
    (allow_blank True) blank means their plan's (None). Never more than this
    machine has. Raises ValueError."""
    from .app_limits import host_capacity
    from .apps import MIN_CPUS, MIN_MEMORY_MB

    host = host_capacity()
    values = {}
    for field, label, integer, low, high in (
        ("max_app_memory_mb", "Memory per app", True, MIN_MEMORY_MB, host["memory_mb"] or 262144),
        ("max_app_cpus", "CPUs per app", False, MIN_CPUS, float(host["cpus"])),
    ):
        raw = (form.get(field) or "").strip().replace(",", ".")
        if raw == "":
            values[field] = None if allow_blank else 0
            continue
        try:
            number = int(raw) if integer else round(float(raw), 2)
        except ValueError:
            raise ValueError(f"{label}: enter a number, or leave it blank.") from None
        if number == 0 and not allow_blank:
            values[field] = 0
            continue
        if not low <= number <= high:
            raise ValueError(f"{label}: must be between {low:g} and {high:g} (what this server has).")
        values[field] = number
    return values
