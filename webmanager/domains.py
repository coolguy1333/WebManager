import re
from urllib.parse import urlsplit

from flask import current_app


DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)


def normalize_domain(value: str) -> str:
    domain = value.strip().lower().rstrip(".")
    if not DOMAIN_RE.fullmatch(domain):
        raise ValueError("Enter a valid domain such as example.com.")
    return domain


def blocked_domain_names(database) -> set[str]:
    return {
        row["name"]
        for row in database.execute("SELECT name FROM blocked_domains").fetchall()
    }


def domain_is_blocked(domain: str, blocked: set[str]) -> bool:
    normalized = domain.lower().rstrip(".")
    return any(
        normalized == denied or normalized.endswith(f".{denied}")
        for denied in blocked
    )


def _current_user():
    from flask import g, has_request_context

    return g.get("user") if has_request_context() else None


ACCESS_CHOICES = {
    "everyone": "Everyone",
    "admins": "Super admins only",
    "chosen": "Chosen teams and people",
}


def domain_usable_by(domain, user) -> bool:
    """Who may put new sites and aliases on a domain.

    Shared domains (no owner) follow their access setting: everyone (the
    default), super admins only, or the chosen administrators' teams and
    people; super admins can always use every one. A domain someone added to
    their own account: only them and super admins, once it is verified."""
    keys = domain.keys()
    if "owner_user_id" not in keys or domain["owner_user_id"] is None:
        access = domain["access"] if "access" in keys and domain["access"] else "everyone"
        if access == "everyone":
            return True
        if user is None:
            return False
        if user["is_admin"]:
            return True
        if access != "chosen":
            return False
        from .db import get_db

        return get_db().execute(
            """
            SELECT 1 FROM domain_access
            WHERE domain_id = :domain
              AND (user_id = :user
                   OR group_id IN (SELECT group_id FROM user_groups WHERE user_id = :user))
            LIMIT 1
            """,
            {"domain": domain["id"], "user": user["id"]},
        ).fetchone() is not None
    if not domain["verified_at"] or user is None:
        return False
    return bool(user["is_admin"]) or domain["owner_user_id"] == user["id"]


def available_domains(database, user=None):
    """Domains a person may put sites on: the shared ones and their own
    verified ones (super admins: every verified one). ``user`` defaults to
    whoever is signed in."""
    user = user if user is not None else _current_user()
    blocked = blocked_domain_names(database)
    return [
        row
        for row in database.execute(
            """
            SELECT domains.*,
                   owners.email AS owner_email, owners.username AS owner_username,
                   COALESCE(primary_root.id, alias_root.id) AS root_site_id,
                   COALESCE(primary_root.name, alias_root.name) AS root_site_name
            FROM domains
            LEFT JOIN sites AS primary_root
              ON primary_root.domain_id = domains.id
             AND primary_root.use_domain_root = 1
            LEFT JOIN site_domain_aliases AS root_alias
              ON root_alias.domain_id = domains.id
             AND root_alias.use_domain_root = 1
            LEFT JOIN sites AS alias_root
              ON alias_root.id = root_alias.site_id
            LEFT JOIN users AS owners ON owners.id = domains.owner_user_id
            ORDER BY domains.is_default DESC, domains.owner_user_id IS NOT NULL,
                     domains.name COLLATE NOCASE
            """
        ).fetchall()
        if not domain_is_blocked(row["name"], blocked) and domain_usable_by(row, user)
    ]


def dashboard_hostname() -> str:
    from .db import get_db

    database = get_db()
    primary = database.execute(
        "SELECT name FROM dashboard_domains WHERE is_primary = 1"
    ).fetchone()
    if primary:
        return primary["name"]
    redirect_uri = current_app.config.get("GOOGLE_REDIRECT_URI", "")
    return (urlsplit(redirect_uri).hostname or "").lower()


def dashboard_hostnames(database) -> set[str]:
    return {
        row["name"]
        for row in database.execute("SELECT name FROM dashboard_domains").fetchall()
    }


def domain_is_dashboard(database, domain: str) -> bool:
    return domain.lower().rstrip(".") in dashboard_hostnames(database)


_TWO_PART_ENDINGS = {"ac", "co", "com", "edu", "gov", "net", "org"}


def cookie_family(hostname: str) -> str:
    """The name a browser lets every host under it share cookies on, as well
    as it can be told without the public suffix list: the last two labels
    (example.com), or three for endings like co.uk. "" for an address or a
    single-label name."""
    hostname = (hostname or "").lower().rstrip(".")
    labels = hostname.split(".")
    if len(labels) < 2 or ":" in hostname or labels[-1].isdigit():
        return ""
    two_part = len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _TWO_PART_ENDINGS
    return ".".join(labels[-3:] if two_part else labels[-2:])


def site_domains_next_to_dashboard(database, extra_dashboard_hosts=()) -> list[tuple[str, str]]:
    """[(site domain, dashboard address)] where websites are hosted on a name
    next to (or under) the dashboard's, like site.example.com beside
    dashboard.example.com. A browser lets such a website set cookies for the
    whole family, so without the "__Host-" sign-in cookie (secure cookies) a
    hosted site could plant its own sign-in cookie on the dashboard."""
    hosts = sorted(dashboard_hostnames(database) | {h.lower().rstrip(".") for h in extra_dashboard_hosts if h})
    families = {host: cookie_family(host) for host in hosts}
    found = []
    for row in database.execute("SELECT name FROM domains ORDER BY name").fetchall():
        family = cookie_family(row["name"])
        for host in hosts:
            if family and family == families[host]:
                found.append((row["name"], host))
                break
    return found


def default_domain(database):
    blocked = blocked_domain_names(database)
    domain = database.execute(
        "SELECT * FROM domains WHERE is_default = 1 AND owner_user_id IS NULL"
    ).fetchone()
    if domain and not domain_is_blocked(domain["name"], blocked):
        return domain
    return None


def site_domain(database, site):
    keys = site.keys()
    if "domain_name" in keys and site["domain_name"]:
        return site["domain_name"]
    if "domain_id" in keys and site["domain_id"]:
        row = database.execute(
            "SELECT name FROM domains WHERE id = ?",
            (site["domain_id"],),
        ).fetchone()
        if row:
            return row["name"]
    fallback = current_app.config.get("SITE_BASE_DOMAIN", "")
    return fallback or None


def site_hostname(database, site) -> str | None:
    domain = site_domain(database, site)
    if not domain:
        return None
    if "use_domain_root" in site.keys() and site["use_domain_root"]:
        return domain
    return f"{site['slug']}.{domain}"


def site_domain_bindings(database, site):
    bindings = []
    domain = site_domain(database, site)
    if domain:
        bindings.append(
            {
                "domain_id": site["domain_id"] if "domain_id" in site.keys() else None,
                "domain": domain,
                "use_domain_root": bool(
                    "use_domain_root" in site.keys() and site["use_domain_root"]
                ),
                "hostname_prefix": None,
                "is_primary": True,
            }
        )
    if "id" not in site.keys():
        return bindings
    bindings.extend(
        {
            "domain_id": row["domain_id"],
            "domain": row["domain_name"],
            "use_domain_root": bool(row["use_domain_root"]),
            "hostname_prefix": row["hostname_prefix"],
            "is_primary": False,
        }
        for row in database.execute(
            """
            SELECT aliases.domain_id, aliases.use_domain_root,
                   aliases.hostname_prefix,
                   domains.name AS domain_name
            FROM site_domain_aliases AS aliases
            JOIN domains ON domains.id = aliases.domain_id
            WHERE aliases.site_id = ?
              AND aliases.domain_id != COALESCE(?, -1)
            ORDER BY domains.name COLLATE NOCASE
            """,
            (
                site["id"],
                site["domain_id"] if "domain_id" in site.keys() else None,
            ),
        ).fetchall()
    )
    return bindings


def binding_hostname(site, binding) -> str:
    if binding["use_domain_root"]:
        return binding["domain"]
    prefix = binding.get("hostname_prefix") or site["slug"]
    return f"{prefix}.{binding['domain']}"


def site_hostnames(database, site) -> list[str]:
    return list(
        dict.fromkeys(
            binding_hostname(site, binding)
            for binding in site_domain_bindings(database, site)
        )
    )


def domain_root_owner(database, domain_id: int, exclude_site_id: int | None = None):
    return database.execute(
        """
        SELECT sites.id, sites.name
        FROM sites
        WHERE sites.domain_id = ?
          AND sites.use_domain_root = 1
          AND sites.id != ?
        UNION ALL
        SELECT sites.id, sites.name
        FROM site_domain_aliases AS aliases
        JOIN sites ON sites.id = aliases.site_id
        WHERE aliases.domain_id = ?
          AND aliases.use_domain_root = 1
          AND sites.id != ?
        LIMIT 1
        """,
        (domain_id, exclude_site_id or -1, domain_id, exclude_site_id or -1),
    ).fetchone()


def hostname_owner(database, hostname: str, exclude_site_id: int | None = None):
    sites = database.execute(
        "SELECT * FROM sites WHERE id != ? ORDER BY id",
        (exclude_site_id or -1,),
    ).fetchall()
    for site in sites:
        if hostname in site_hostnames(database, site):
            return site
    return None
