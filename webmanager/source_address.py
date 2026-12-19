"""Changing a source's address (where its Git repository is), in place.

When a repository moves (renamed, or transferred to another account or
organisation) its source keeps everything: the same id, sites, domains,
addresses, settings, deploy hook, deploy history and app data. Only the stored
address changes (and the branch, when one is given), and only after this
server has read the new address the way Test connection does, with the owner's
access: for a private GitHub repository through the owner's GitHub App
installations, asked again first so a repository that moved to an
organisation the App is installed on is found. If that test fails, nothing
changes.

Nothing is cloned here. The next update clones the new address into a staging
folder and swaps it in only after a good clone (clone_repository), so the
sites keep running from what they have meanwhile. That check is moved up to
now, and an update that was waiting from the old address is dropped.

Used by the Sources page, the Claude connector (through that page's action)
and `webmanager-source-address` on the server.
"""

from contextlib import nullcontext
from pathlib import Path

from . import github
from .git_service import (
    GitError,
    check_repository_host,
    display_repo_url,
    normalize_repo_url,
    owner_git_options,
    remove_repository_path,
    repo_name_from_url,
    test_repository_access,
    validate_repo_url,
)

BRANCH_MAX = 200


def _managed(app, path) -> bool:
    root = Path(app.config["REPOSITORY_ROOT"]).resolve()
    return root in Path(path).resolve().parents


class AddressError(Exception):
    """Why the address wasn't changed (nothing was)."""


def change_address(app, database, repository_id: int, address: str, branch: str | None = None, *,
                   actor_is_admin: bool) -> dict:
    """Point source ``repository_id`` at ``address``. ``branch``: None keeps
    the current one (unless the address names one), "" means the repository's
    default branch. Raises AddressError, having changed nothing, if the new
    address can't be read. Returns {"name", "old_url", "url", "old_branch",
    "branch", "message"}."""
    repository = database.execute("SELECT * FROM repositories WHERE id = ?", (repository_id,)).fetchone()
    if repository is None:
        raise AddressError("There is no such source.")
    owner_id = repository["user_id"]
    url, branch_in_url = normalize_repo_url(address or "")
    if not url:
        raise AddressError("Enter the repository's new address.")
    if branch is None:
        new_branch = branch_in_url or repository["branch"]
    else:
        new_branch = branch.strip() or branch_in_url
    new_branch = new_branch or None
    if new_branch and len(new_branch) > BRANCH_MAX:
        raise AddressError(f"Branch names are at most {BRANCH_MAX} characters.")
    lan_hosts = app.config.get("LAN_GIT_HOSTS") or ""
    try:
        url = validate_repo_url(url)
        # Updates run with the owner's rights, so the owner must be allowed to
        # use the address; someone else changing it must be allowed to as well.
        git_options = owner_git_options(database, owner_id, url, lan_hosts)
        if not actor_is_admin and git_options is None:
            git_options = check_repository_host(url, lan_hosts)
    except GitError as exc:
        raise AddressError(str(exc)) from exc
    stored = display_repo_url(url)
    if stored == repository["url"] and new_branch == repository["branch"]:
        raise AddressError("That already is this source's address and branch: nothing to change.")

    # A repository that moved to another account or organisation is reached
    # through another installation of the GitHub App: ask GitHub again, and
    # never reuse a token kept for the new address from before.
    if github.is_github_url(url):
        github.refresh_app_repositories(database, owner_id)
        github.forget_repository(url)
    result = test_repository_access(url, new_branch, git_env=github.git_env_for(database, owner_id, url),
                                    git_options=git_options)
    if not result["ok"]:
        raise AddressError(
            f"This server can't read {stored}, so the address was not changed: {result['message']}"
            f"{github.failure_hint(database, owner_id, url)}"
        )

    refresh_manager = app.extensions.get("repository_refresh_manager")
    lock = refresh_manager.repository_lock(repository_id, wait=False) if refresh_manager else nullcontext(True)
    with lock as acquired:
        if not acquired:
            raise AddressError("An update of this source is running right now. Try again in a minute.")
        current = database.execute("SELECT * FROM repositories WHERE id = ?", (repository_id,)).fetchone()
        if current is None or current["url"] != repository["url"]:
            raise AddressError("The source changed meanwhile. Look at it again and try again.")
        # Its name comes from the address, unless someone chose another.
        name = (repo_name_from_url(url) if repository["name"] == repo_name_from_url(repository["url"])
                else repository["name"])
        updated = database.execute(
            """
            UPDATE repositories
            SET url = ?, branch = ?, name = ?,
                status = CASE WHEN status = 'update_available' THEN 'ready' ELSE status END,
                pending_path = NULL, pending_commit = NULL, pending_at = NULL,
                update_state = 'idle', update_error = NULL,
                next_refresh_at = CASE WHEN auto_refresh_minutes IS NULL THEN next_refresh_at
                                       ELSE CURRENT_TIMESTAMP END,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND url = ?
            """,
            (stored, new_branch, name, repository_id, repository["url"]),
        ).rowcount
        database.commit()
        if not updated:
            raise AddressError("The source changed meanwhile. Look at it again and try again.")
        if current["pending_path"] and _managed(app, current["pending_path"]):
            # An update fetched from the old address; the next check fetches from the new one.
            remove_repository_path(Path(current["pending_path"]))
    if github.is_github_url(repository["url"]):
        github.forget_repository(repository["url"])

    branch_text = f" (branch {new_branch})" if new_branch else ""
    old_shown = display_repo_url(repository["url"])  # never a user:password@ saved long ago
    message = (f"{name} now comes from {stored}{branch_text}, not {old_shown}. Its sites keep "
               "running; the next update pulls from the new address and puts it online only after a good clone.")
    return {"name": name, "old_url": old_shown, "url": stored, "old_branch": repository["branch"],
            "branch": new_branch, "message": message}


ACTIVITY_LABEL = "Changed a source's address"


def run_command(argv) -> int:
    """`sudo webmanager-source-address`: list the sources, or change one's
    address, on the server itself (no sign-in needed). Run it on the primary."""
    import argparse
    import sys

    from . import activity, create_app
    from .db import get_db

    parser = argparse.ArgumentParser(
        prog="webmanager-source-address",
        description="Point a source at its repository's new address. Its sites, domains, settings and "
                    "history stay; the new address is tested first and nothing changes if it can't be read. "
                    "Without arguments, lists the sources.")
    parser.add_argument("source_id", nargs="?", type=int, help="the source's id (see the list)")
    parser.add_argument("address", nargs="?", help="the repository's new address")
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--branch", help="use this branch (default: keep the current one)")
    which.add_argument("--default-branch", action="store_true", help="use the repository's default branch")
    args = parser.parse_args(argv)
    if args.source_id is not None and not args.address:
        parser.error("give the new address after the source id")

    app = create_app({"BACKGROUND_TASKS": False})
    with app.app_context():
        database = get_db()
        if args.source_id is None:
            rows = database.execute(
                """
                SELECT repositories.id, repositories.name, repositories.url, repositories.branch,
                       (SELECT COUNT(*) FROM sites WHERE sites.repository_id = repositories.id) AS sites
                FROM repositories ORDER BY repositories.id
                """
            ).fetchall()
            for row in rows:
                print(f"{row['id']:>5}  {row['name']}  {row['url']}  "
                      f"[{row['branch'] or 'default branch'}]  {row['sites']} site(s)")
            if not rows:
                print("No sources yet.")
            return 0
        manager = app.extensions.get("replication_manager")
        if manager is not None and manager.is_replica:
            print("This server is a replica: its database is a copy of the primary's. Run this on the primary.",
                  file=sys.stderr)
            return 1
        branch = "" if args.default_branch else args.branch
        try:
            outcome = change_address(app, database, args.source_id, args.address, branch, actor_is_admin=True)
        except AddressError as exc:
            database.rollback()
            activity.record(database, ACTIVITY_LABEL, f"Source {args.source_id} (server command): {exc}",
                            ok=False)
            print(f"Not changed: {exc}", file=sys.stderr)
            return 1
        activity.record(database, ACTIVITY_LABEL,
                        f"{outcome['name']}: {outcome['old_url']} → {outcome['url']}"
                        f"{' (branch ' + outcome['branch'] + ')' if outcome['branch'] else ''} (server command)")
        print(outcome["message"])
        return 0
