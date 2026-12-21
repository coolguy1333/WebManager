"""Teams and sharing for everyone, not just administrators.

Anyone signed in can make **personal teams** (a name and some people) and
**share their own sites and apps** with a person or a team, as "Can view" or
"Can manage". This is separate from the administrators' teams (groups), which
can carry permissions: a personal team never grants a permission, only access
to the sites shared with it.

- Only a site's owner (or someone who manages every site) shares it.
- A site can be shared with a team its owner owns or belongs to.
- "Can manage" lets people start, stop, restart and change a site's settings,
  but not delete it, change its source, or share it on.
- Only a team's owner adds or removes people; members can leave.

Access from these shares is added to access_control.site_access_levels, so
every page and list that respects sharing respects these too.
"""

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from .access_control import RESOURCE_MANAGE_ALL, has_permission
from .db import get_db
from .security import login_required, validate_csrf

bp = Blueprint("sharing", __name__)

MAX_TEAMS = 20
MAX_MEMBERS = 100
MAX_SHARES = 50
NAME_MAX = 60
ROLES = {"viewer": "Can view", "operator": "Can manage"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL COLLATE NOCASE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (owner_user_id, name)
);
CREATE TABLE IF NOT EXISTS team_members (
    team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (team_id, user_id)
);
CREATE TABLE IF NOT EXISTS site_shares (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_id INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    team_id INTEGER REFERENCES teams(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('viewer', 'operator')),
    created_by INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((user_id IS NOT NULL) != (team_id IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS site_shares_user_uq ON site_shares(site_id, user_id) WHERE user_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS site_shares_team_uq ON site_shares(site_id, team_id) WHERE team_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS team_members_user_idx ON team_members(user_id);
"""


def ensure_tables(database):
    database.executescript(SCHEMA)


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------
def _person_label(row) -> str:
    return row["display_name"] or row["email"] or row["username"]


def teams_for(database, user_id):
    """Teams someone owns or is in: [{id, name, owner_user_id, owner, owns, members}]."""
    rows = database.execute(
        """
        SELECT teams.*, owners.display_name, owners.email, owners.username,
               (SELECT COUNT(*) FROM team_members WHERE team_members.team_id = teams.id) AS member_count
        FROM teams JOIN users AS owners ON owners.id = teams.owner_user_id
        WHERE teams.owner_user_id = ?
           OR teams.id IN (SELECT team_id FROM team_members WHERE user_id = ?)
        ORDER BY teams.owner_user_id != ?, teams.name COLLATE NOCASE
        """,
        (user_id, user_id, user_id),
    ).fetchall()
    teams = []
    for row in rows:
        owns = row["owner_user_id"] == user_id
        members = database.execute(
            """
            SELECT users.id, users.display_name, users.email, users.username
            FROM team_members JOIN users ON users.id = team_members.user_id
            WHERE team_members.team_id = ? ORDER BY users.email COLLATE NOCASE
            """,
            (row["id"],),
        ).fetchall() if owns else []
        teams.append({
            "id": row["id"], "name": row["name"], "owns": owns, "owner": _person_label(row),
            "member_count": row["member_count"], "members": members,
        })
    return teams


def shares_of(database, site_id):
    return database.execute(
        """
        SELECT site_shares.*, users.display_name, users.email, users.username, teams.name AS team_name
        FROM site_shares
        LEFT JOIN users ON users.id = site_shares.user_id
        LEFT JOIN teams ON teams.id = site_shares.team_id
        WHERE site_shares.site_id = ?
        ORDER BY site_shares.team_id IS NULL, teams.name COLLATE NOCASE, users.email COLLATE NOCASE
        """,
        (site_id,),
    ).fetchall()


def find_person(database, email: str):
    email = (email or "").strip()
    if not email or len(email) > 254:
        return None
    return database.execute(
        "SELECT * FROM users WHERE lower(email) = lower(?) AND is_active = 1", (email,)
    ).fetchone()


def can_share(site) -> bool:
    """Only the owner (or someone who manages every site) shares a site."""
    return bool(g.user) and (site["user_id"] == g.user["id"] or has_permission(RESOURCE_MANAGE_ALL))


def _owned_team(team_id: int):
    team = get_db().execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    if team is None or team["owner_user_id"] != g.user["id"]:
        abort(404)
    return team


def _clean_name(raw) -> str:
    name = " ".join((raw or "").split())
    if not name or len(name) > NAME_MAX:
        raise ValueError(f"Give the team a name of up to {NAME_MAX} characters.")
    return name


def _back():
    return redirect(url_for("sharing.teams"))


# ---------------------------------------------------------------------------
# Teams
# ---------------------------------------------------------------------------
@bp.get("/teams")
@login_required
def teams():
    from .access_control import LEVEL_LABELS, admin_teams_for, site_access_levels, site_access_sources

    database = get_db()
    # The same sites, at the same levels, as the Sites list
    # (access_control.site_access_levels), with where each comes from.
    levels = site_access_levels(database, g.user["id"])
    sources = site_access_sources(database, g.user["id"])
    shared_with_me = []
    if sources:
        rows = database.execute(
            f"""
            SELECT sites.id, sites.name, sites.kind FROM sites
            WHERE sites.id IN ({",".join("?" for _ in sources)}) ORDER BY sites.name COLLATE NOCASE
            """,
            tuple(sources),
        ).fetchall()
        shared_with_me = [
            {"id": row["id"], "name": row["name"], "kind": row["kind"], "level": levels[row["id"]],
             "sources": sources[row["id"]]}
            for row in rows
        ]
    return render_template(
        "teams.html",
        title="Teams and sharing",
        teams=teams_for(database, g.user["id"]),
        admin_teams=admin_teams_for(database, g.user["id"]),
        shared_with_me=shared_with_me,
        level_labels=LEVEL_LABELS,
        roles=ROLES,
        max_teams=MAX_TEAMS,
    )


@bp.post("/teams")
@login_required
def create_team():
    validate_csrf()
    database = get_db()
    try:
        name = _clean_name(request.form.get("name"))
    except ValueError as exc:
        flash(str(exc), "error")
        return _back()
    owned = database.execute("SELECT COUNT(*) FROM teams WHERE owner_user_id = ?", (g.user["id"],)).fetchone()[0]
    if owned >= MAX_TEAMS:
        flash(f"You can have up to {MAX_TEAMS} teams. Delete one first.", "error")
        return _back()
    if database.execute("SELECT 1 FROM teams WHERE owner_user_id = ? AND name = ?", (g.user["id"], name)).fetchone():
        flash(f"You already have a team called {name}.", "error")
        return _back()
    database.execute("INSERT INTO teams (owner_user_id, name) VALUES (?, ?)", (g.user["id"], name))
    database.commit()
    flash(f"Made the team {name}. Add people to it, then share sites with it.", "success")
    return _back()


@bp.post("/teams/<int:team_id>/rename")
@login_required
def rename_team(team_id):
    validate_csrf()
    team = _owned_team(team_id)
    database = get_db()
    try:
        name = _clean_name(request.form.get("name"))
    except ValueError as exc:
        flash(str(exc), "error")
        return _back()
    if database.execute("SELECT 1 FROM teams WHERE owner_user_id = ? AND name = ? AND id != ?",
                        (g.user["id"], name, team_id)).fetchone():
        flash(f"You already have a team called {name}.", "error")
        return _back()
    database.execute("UPDATE teams SET name = ? WHERE id = ?", (name, team["id"]))
    database.commit()
    flash("Renamed.", "success")
    return _back()


@bp.post("/teams/<int:team_id>/delete")
@login_required
def delete_team(team_id):
    validate_csrf()
    team = _owned_team(team_id)
    database = get_db()
    database.execute("DELETE FROM teams WHERE id = ?", (team["id"],))
    database.commit()
    flash(f"Deleted the team {team['name']}. Sites shared with it aren't shared with its people any more.",
          "success")
    return _back()


@bp.post("/teams/<int:team_id>/members")
@login_required
def add_member(team_id):
    validate_csrf()
    team = _owned_team(team_id)
    database = get_db()
    person = find_person(database, request.form.get("email"))
    if person is None:
        flash("No account here has that email. They need to sign in to WebManager once first.", "error")
        return _back()
    if person["id"] == g.user["id"]:
        flash("You don't need to add yourself: you own the team.", "error")
        return _back()
    count = database.execute("SELECT COUNT(*) FROM team_members WHERE team_id = ?", (team["id"],)).fetchone()[0]
    if count >= MAX_MEMBERS:
        flash(f"A team can have up to {MAX_MEMBERS} people.", "error")
        return _back()
    added = database.execute(
        "INSERT OR IGNORE INTO team_members (team_id, user_id) VALUES (?, ?)", (team["id"], person["id"])
    ).rowcount
    database.commit()
    if added:
        flash(f"Added {_person_label(person)} to {team['name']}.", "success")
    else:
        flash(f"{_person_label(person)} is already in {team['name']}.", "info")
    return _back()


@bp.post("/teams/<int:team_id>/members/<int:user_id>/remove")
@login_required
def remove_member(team_id, user_id):
    """The team's owner removes someone, or a member leaves."""
    validate_csrf()
    database = get_db()
    team = database.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    leaving = user_id == g.user["id"]
    if team is None or not (team["owner_user_id"] == g.user["id"] or leaving):
        abort(404)
    if not database.execute("SELECT 1 FROM team_members WHERE team_id = ? AND user_id = ?",
                            (team_id, user_id)).fetchone():
        abort(404)
    database.execute("DELETE FROM team_members WHERE team_id = ? AND user_id = ?", (team_id, user_id))
    database.commit()
    flash(f"You left {team['name']}." if leaving else "Removed from the team.", "success")
    return _back()


# ---------------------------------------------------------------------------
# Sharing a site
# ---------------------------------------------------------------------------
def _shareable_site(site_id: int):
    site = get_db().execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
    if site is None or not can_share(site):
        abort(404)
    return site


def _site_back(site_id):
    return redirect(url_for("deployments.site_detail", site_id=site_id) + "#sharing")


@bp.post("/sites/<int:site_id>/shares")
@login_required
def add_share(site_id):
    validate_csrf()
    site = _shareable_site(site_id)
    database = get_db()
    role = request.form.get("role", "viewer")
    if role not in ROLES:
        abort(400)
    count = database.execute("SELECT COUNT(*) FROM site_shares WHERE site_id = ?", (site_id,)).fetchone()[0]
    full = count >= MAX_SHARES

    def already_shared(column, value):
        # Changing what an existing share may do adds nothing, so the limit
        # doesn't apply to it.
        return database.execute(
            f"SELECT 1 FROM site_shares WHERE site_id = ? AND {column} = ?", (site_id, value)  # noqa: S608
        ).fetchone() is not None

    def refuse_full():
        flash(f"A site can be shared up to {MAX_SHARES} times.", "error")
        return _site_back(site_id)

    raw_team = request.form.get("team_id", "").strip()
    if raw_team:
        if not raw_team.isdigit():
            abort(400)
        # Teams the site's owner owns or is in.
        team = database.execute(
            """
            SELECT * FROM teams WHERE id = ? AND (owner_user_id = ?
                OR id IN (SELECT team_id FROM team_members WHERE user_id = ?))
            """,
            (int(raw_team), site["user_id"], site["user_id"]),
        ).fetchone()
        if team is None:
            abort(404)
        if full and not already_shared("team_id", team["id"]):
            return refuse_full()
        database.execute(
            """
            INSERT INTO site_shares (site_id, team_id, role, created_by) VALUES (?, ?, ?, ?)
            ON CONFLICT(site_id, team_id) WHERE team_id IS NOT NULL DO UPDATE SET role = excluded.role
            """,
            (site_id, team["id"], role, g.user["id"]),
        )
        who = f"the team {team['name']}"
    else:
        person = find_person(database, request.form.get("email"))
        if person is None:
            flash("No account here has that email. They need to sign in to WebManager once first.", "error")
            return _site_back(site_id)
        if person["id"] == site["user_id"]:
            flash("That's the site's owner; they already have full access.", "error")
            return _site_back(site_id)
        if full and not already_shared("user_id", person["id"]):
            return refuse_full()
        database.execute(
            """
            INSERT INTO site_shares (site_id, user_id, role, created_by) VALUES (?, ?, ?, ?)
            ON CONFLICT(site_id, user_id) WHERE user_id IS NOT NULL DO UPDATE SET role = excluded.role
            """,
            (site_id, person["id"], role, g.user["id"]),
        )
        who = _person_label(person)
    database.commit()
    flash(f"Shared {site['name']} with {who} ({ROLES[role].lower()}).", "success")
    return _site_back(site_id)


@bp.post("/sites/<int:site_id>/shares/<int:share_id>/delete")
@login_required
def remove_share(site_id, share_id):
    validate_csrf()
    _shareable_site(site_id)
    database = get_db()
    if database.execute("DELETE FROM site_shares WHERE id = ? AND site_id = ?", (share_id, site_id)).rowcount == 0:
        abort(404)
    database.commit()
    flash("Stopped sharing.", "success")
    return _site_back(site_id)
