from functools import wraps

from flask import abort, g


RESOURCE_VIEW_ALL = "resources.view_all"
RESOURCE_MANAGE_ALL = "resources.manage_all"
USERS_MANAGE = "users.manage"
GROUPS_MANAGE = "groups.manage"
ACCESS_MANAGE = "access.manage"


def is_admin():
    return bool(g.user and g.user["is_admin"])


def has_permission(code):
    return bool(g.user) and (is_admin() or code in getattr(g, "permissions", set()))


def delegable():
    """Permissions this person may grant to others: their teams', not their plan's."""
    return set(getattr(g, "delegable_permissions", getattr(g, "permissions", set())))


def can_view_resource(owner_id):
    return bool(g.user) and (
        owner_id == g.user["id"]
        or has_permission(RESOURCE_VIEW_ALL)
        or has_permission(RESOURCE_MANAGE_ALL)
    )


def can_manage_resource(owner_id):
    return bool(g.user) and (
        owner_id == g.user["id"]
        or has_permission(RESOURCE_MANAGE_ALL)
    )


def site_access_levels(database, user_id, personal=True):
    """{site id: 1 (view) or 2 (manage)} from administrators' grants (site and
    pool access) and, with ``personal``, from sites their owners shared
    (sharing.py: with this person, or a team they own or are in)."""
    personal_sql = """
            UNION ALL

            SELECT site_shares.site_id,
                   CASE site_shares.role WHEN 'operator' THEN 2 ELSE 1 END AS level
            FROM site_shares
            WHERE site_shares.user_id = :user

            UNION ALL

            SELECT site_shares.site_id,
                   CASE site_shares.role WHEN 'operator' THEN 2 ELSE 1 END AS level
            FROM site_shares
            JOIN teams ON teams.id = site_shares.team_id
            WHERE teams.owner_user_id = :user
               OR teams.id IN (SELECT team_id FROM team_members WHERE user_id = :user)
    """ if personal else ""
    rows = database.execute(
        f"""
        SELECT site_id, MAX(level) AS level
        FROM (
            SELECT site_acl.site_id,
                   CASE site_acl.role WHEN 'operator' THEN 2 ELSE 1 END AS level
            FROM site_acl
            WHERE site_acl.user_id = :user

            UNION ALL

            SELECT site_acl.site_id,
                   CASE site_acl.role WHEN 'operator' THEN 2 ELSE 1 END AS level
            FROM site_acl
            JOIN user_groups ON user_groups.group_id = site_acl.group_id
            WHERE user_groups.user_id = :user

            UNION ALL

            SELECT pool_sites.site_id,
                   CASE pool_acl.role WHEN 'operator' THEN 2 ELSE 1 END AS level
            FROM pool_acl
            JOIN pool_sites ON pool_sites.pool_id = pool_acl.pool_id
            WHERE pool_acl.user_id = :user

            UNION ALL

            SELECT pool_sites.site_id,
                   CASE pool_acl.role WHEN 'operator' THEN 2 ELSE 1 END AS level
            FROM pool_acl
            JOIN user_groups ON user_groups.group_id = pool_acl.group_id
            JOIN pool_sites ON pool_sites.pool_id = pool_acl.pool_id
            WHERE user_groups.user_id = :user
            {personal_sql}
        )
        GROUP BY site_id
        """,
        {"user": user_id},
    ).fetchall()
    return {row["site_id"]: row["level"] for row in rows}


def can_view_site(site, database=None):
    if not g.user:
        return False
    if can_view_resource(site["user_id"]):
        return True
    if database is None:
        from .db import get_db

        database = get_db()
    return site_access_levels(database, g.user["id"]).get(site["id"], 0) >= 1


def can_manage_site(site, database=None):
    if not g.user:
        return False
    if can_manage_resource(site["user_id"]):
        return True
    if database is None:
        from .db import get_db

        database = get_db()
    return site_access_levels(database, g.user["id"]).get(site["id"], 0) >= 2


def can_delete_site(site, database=None):
    """Deleting needs more than a share: the owner, someone who manages every
    site, or an administrator's "Can manage" grant. A site shared by its owner
    as "Can manage" can be run and changed, not deleted."""
    if not g.user:
        return False
    if can_manage_resource(site["user_id"]):
        return True
    if database is None:
        from .db import get_db

        database = get_db()
    return site_access_levels(database, g.user["id"], personal=False).get(site["id"], 0) >= 2


def admin_access_required(*permissions):
    def decorator(view):
        @wraps(view)
        def wrapped_view(**kwargs):
            if g.user is None:
                abort(401)
            if not is_admin() and not any(has_permission(code) for code in permissions):
                abort(403)
            return view(**kwargs)

        return wrapped_view

    return decorator


LEVEL_LABELS = {1: "Can view", 2: "Can manage"}


def _level(role) -> int:
    return 2 if role == "operator" else 1


def _person(row, prefix="") -> str:
    return row[f"{prefix}display_name"] or row[f"{prefix}email"] or row[f"{prefix}username"] or "someone"


def site_access_sources(database, user_id) -> dict:
    """{site id: [{"text", "level"}]}: where someone's access to each site
    they don't own comes from, in plain words ("Shared with you by Sam",
    "Through the Design admin team", "Through the Shop pool, given to you by
    an administrator"). The sites and the highest level always match
    site_access_levels(); this only explains them."""
    levels = site_access_levels(database, user_id)
    owned = {row["id"] for row in database.execute("SELECT id FROM sites WHERE user_id = ?", (user_id,))}
    sources: dict[int, list] = {site_id: [] for site_id in levels if site_id not in owned}
    if not sources:
        return {}

    def add(site_id, text, role):
        if site_id in sources:
            entry = {"text": text, "level": _level(role)}
            if entry not in sources[site_id]:
                sources[site_id].append(entry)

    for row in database.execute(
        """
        SELECT site_shares.site_id, site_shares.role, teams.name AS team_name,
               owners.display_name, owners.email, owners.username
        FROM site_shares
        JOIN sites ON sites.id = site_shares.site_id
        JOIN users AS owners ON owners.id = sites.user_id
        LEFT JOIN teams ON teams.id = site_shares.team_id
        WHERE site_shares.user_id = :user
           OR teams.owner_user_id = :user
           OR teams.id IN (SELECT team_id FROM team_members WHERE user_id = :user)
        """,
        {"user": user_id},
    ):
        by = _person(row)
        add(row["site_id"], f"Shared with your team {row['team_name']} by {by}" if row["team_name"]
            else f"Shared with you by {by}", row["role"])
    for row in database.execute(
        """
        SELECT site_acl.site_id, site_acl.role, groups.name AS group_name
        FROM site_acl LEFT JOIN groups ON groups.id = site_acl.group_id
        WHERE site_acl.user_id = :user
           OR site_acl.group_id IN (SELECT group_id FROM user_groups WHERE user_id = :user)
        """,
        {"user": user_id},
    ):
        add(row["site_id"], f"Through the {row['group_name']} admin team" if row["group_name"]
            else "Given to you by an administrator", row["role"])
    for row in database.execute(
        """
        SELECT pool_sites.site_id, pool_acl.role, pools.name AS pool_name, groups.name AS group_name
        FROM pool_acl
        JOIN pools ON pools.id = pool_acl.pool_id
        JOIN pool_sites ON pool_sites.pool_id = pool_acl.pool_id
        LEFT JOIN groups ON groups.id = pool_acl.group_id
        WHERE pool_acl.user_id = :user
           OR pool_acl.group_id IN (SELECT group_id FROM user_groups WHERE user_id = :user)
        """,
        {"user": user_id},
    ):
        add(row["site_id"], f"Through the {row['pool_name']} pool, given to the {row['group_name']} admin team"
            if row["group_name"] else f"Through the {row['pool_name']} pool, given to you by an administrator",
            row["role"])
    return sources


def admin_teams_for(database, user_id) -> list[dict]:
    """The administrators' teams (groups) someone is in, read-only: [{"id",
    "name", "description", "sites": [{"id", "name", "kind", "level"}],
    "pools": [{"name", "level", "sites": [...]}], "permissions": [{"name",
    "description"}]}]."""
    teams = []
    for group in database.execute(
        """
        SELECT groups.id, groups.name, groups.description FROM groups
        JOIN user_groups ON user_groups.group_id = groups.id
        WHERE user_groups.user_id = ? ORDER BY groups.name COLLATE NOCASE
        """,
        (user_id,),
    ).fetchall():
        sites = [
            {"id": row["id"], "name": row["name"], "kind": row["kind"], "level": _level(row["role"])}
            for row in database.execute(
                """
                SELECT sites.id, sites.name, sites.kind, site_acl.role FROM site_acl
                JOIN sites ON sites.id = site_acl.site_id
                WHERE site_acl.group_id = ? ORDER BY sites.name COLLATE NOCASE
                """,
                (group["id"],),
            )
        ]
        pools = []
        for pool in database.execute(
            """
            SELECT pools.id, pools.name, pool_acl.role FROM pool_acl
            JOIN pools ON pools.id = pool_acl.pool_id
            WHERE pool_acl.group_id = ? ORDER BY pools.name COLLATE NOCASE
            """,
            (group["id"],),
        ).fetchall():
            pools.append({
                "name": pool["name"], "level": _level(pool["role"]),
                "sites": [dict(row) for row in database.execute(
                    "SELECT sites.id, sites.name, sites.kind FROM pool_sites JOIN sites ON sites.id = pool_sites.site_id "
                    "WHERE pool_sites.pool_id = ? ORDER BY sites.name COLLATE NOCASE", (pool["id"],))],
            })
        permissions = [dict(row) for row in database.execute(
            """
            SELECT permissions.name, permissions.description FROM group_permissions
            JOIN permissions ON permissions.code = group_permissions.permission_code
            WHERE group_permissions.group_id = ? ORDER BY permissions.name
            """,
            (group["id"],),
        )]
        teams.append({"id": group["id"], "name": group["name"], "description": group["description"],
                      "sites": sites, "pools": pools, "permissions": permissions})
    return teams
