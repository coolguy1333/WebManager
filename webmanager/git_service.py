import ipaddress
import os
import re
import shutil
import socket
import subprocess
import uuid
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse, urlunparse


IGNORED_FOLDERS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
}
INDEX_NAMES = ("index.html", "index.htm")
SCP_STYLE_RE = re.compile(r"^[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+:[^\s]+$")


class GitError(RuntimeError):
    pass


def validate_repo_url(url: str) -> str:
    url = url.strip()
    if not url:
        raise GitError("Repository URL is required.")
    if len(url) > 2048:
        raise GitError("Repository URL is too long.")

    if SCP_STYLE_RE.fullmatch(url):
        return url

    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https", "ssh", "git"} or not parsed.hostname:
        raise GitError("Use an HTTP(S), SSH, or Git repository URL.")
    return url


def is_ssh_url(url: str) -> bool:
    """An SSH address (git@host:path or ssh://…), which Git reads with the
    server's own deploy key."""
    url = (url or "").strip()
    return bool(SCP_STYLE_RE.fullmatch(url)) or url.lower().startswith("ssh://")


SSH_ADMIN_ONLY = ("SSH addresses use this server's own deploy key, which only super admins can use. "
                  "Use the repository's https address instead.")


def repository_host(url: str) -> str:
    if SCP_STYLE_RE.fullmatch(url):
        return url.split("@", 1)[1].split(":", 1)[0].lower()
    return (urlparse(url).hostname or "").lower()


def parse_lan_git_hosts(text) -> tuple[set[str], set[str]]:
    """WEBMANAGER_LAN_GIT_HOSTS ("gitea.lan,192.168.1.20") as (host names,
    IP addresses): the LAN Git servers a super admin lets everyone use."""
    names, addresses = set(), set()
    for item in str(text or "").replace(";", ",").replace(" ", ",").split(","):
        item = item.strip().lower().rstrip(".")
        if not item:
            continue
        try:
            addresses.add(str(ipaddress.ip_address(item)))
        except ValueError:
            names.add(item)
    return names, addresses


def _never_allowed(ip) -> bool:
    """This server itself, cloud metadata (169.254.x.x) and addresses that
    reach nothing real: refused even for allow-listed LAN hosts."""
    return ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified


def check_repository_host(url: str, lan_hosts="") -> list[str]:
    """Check a repository URL from someone who isn't a super admin, and return
    the Git options that hold Git to what was checked.

    Refused: this server (loopback), link-local (169.254.x.x metadata
    endpoints), multicast and unspecified addresses, and private or other
    non-public addresses (192.168.x.x, 10.x, 100.64.x.x…) unless the host or
    its address is on the super admins' LAN Git host list (lan_hosts, see
    parse_lan_git_hosts). git:// addresses are refused (only https can be
    pinned).

    Git would look the name up again and follow redirects, so a name that
    resolves elsewhere a moment later, or a public page redirecting to
    127.0.0.1, would get past a check done here alone. The returned options
    turn redirects off and pin the host to the addresses checked here
    (http.curloptResolve). Pass them to test_repository_access and
    clone_repository as git_options.
    """
    if is_ssh_url(url):
        raise GitError(SSH_ADMIN_ONLY)
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise GitError("Use the repository's https address.")
    host = repository_host(url).strip("[]")
    if not host:
        raise GitError("The repository URL has no host.")
    # Git is held to the addresses checked here by a pin on the host's exact
    # name. A name Git's HTTP library would look up under another spelling
    # ("example.com." with the dot, or a non-ASCII name it turns into
    # punycode) slips out of that pin and is looked up again, unchecked.
    if host.endswith(".") or not host.isascii():
        raise GitError(
            "Write the repository's host as a plain name with no dot at the end "
            "(for a name with accented letters, use its xn-- form)."
        )
    if host == "localhost" or host.endswith(".localhost"):
        raise GitError("Repositories on this server itself can't be used.")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise GitError("The repository URL has an invalid port.") from None
    try:
        addresses = {
            info[4][0]
            for info in socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        }
    except (socket.gaierror, UnicodeError, OSError):
        addresses = set()
    if not addresses:
        # Git would look it up again and might get an answer this didn't check.
        raise GitError("That address doesn't exist (the server can't find its host). Check for a typo.")
    allowed_names, allowed_addresses = parse_lan_git_hosts(lan_hosts)
    host_allowed = host in allowed_names
    pinned = []
    for address in sorted(addresses):
        ip = ipaddress.ip_address(address.split("%", 1)[0])
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if _never_allowed(ip):
            raise GitError(
                "That repository address points at this server or a reserved network "
                "address, which isn't allowed."
            )
        if not ip.is_global and not host_allowed and str(ip) not in allowed_addresses:
            raise GitError(
                "That repository is on a private network address, which only super admins can use. "
                "Ask an administrator to add the Git server to the allowed LAN Git hosts."
            )
        pinned.append(f"[{ip}]" if ip.version == 6 else str(ip))
    return [
        "-c", "http.followRedirects=false",
        "-c", f"http.curloptResolve={host}:{port}:{','.join(pinned)}",
    ]


GENERIC_GIT_ERROR = "Git couldn't read the repository at that address. Check the address, or ask an administrator."


# A repository's web page (or a page inside it) pasted instead of its Git
# address: https://github.com/you/project, …/tree/main/docs, …/-/tree/main.
_WEB_PAGE_RE = re.compile(
    r"^(?P<base>https?://[^/\s]+/[^/\s]+/[^/\s?#]+?)(?:\.git)?/?"
    r"(?:/(?:-/)?(?:tree|src/branch|src)/(?P<branch>[^/?#\s]+)[^?#\s]*)?(?:[?#].*)?$"
)
# host/owner/project without https:// in front.
_BARE_RE = re.compile(r"^(?P<host>[A-Za-z0-9.-]+\.[A-Za-z]{2,})/(?P<path>[^\s]+)$")


def normalize_repo_url(text: str) -> tuple[str, str | None]:
    """Turn whatever was pasted into a Git address, and a branch if the paste
    named one: "github.com/you/site" and "https://github.com/you/site/tree/dev"
    become ("https://github.com/you/site.git", None / "dev"). SSH addresses
    (git@host:you/site.git, ssh://…) are kept as they are."""
    text = (text or "").strip()
    if not text or SCP_STYLE_RE.fullmatch(text) or text.startswith(("ssh://", "git://")):
        return text, None
    bare = _BARE_RE.fullmatch(text)
    if bare and "://" not in text:
        text = f"https://{text}"
    match = _WEB_PAGE_RE.fullmatch(text)
    if match is None:
        return text, None
    base = match.group("base")
    if base.lower().endswith(".git"):
        base = base[:-4]
    return f"{base}.git", match.group("branch")


def explain_git_error(detail: str, url: str = "", branch: str | None = None) -> str:
    """What a Git failure means, in plain words, with what to do."""
    text = (detail or "").lower()
    # Who reads this isn't known here, so it gives no deploy-key or SSH advice
    # (only super admins may use those); the pages add what fits the reader.
    if "permission denied (publickey" in text or "could not read from remote repository" in text and is_ssh_url(url):
        return ("The server's deploy key can't read this repository: a super admin has to add it to the "
                "repository as a read-only deploy key.")
    if "host key verification failed" in text:
        return ("The Git server's identity changed since this server last connected, so the connection "
                "was refused for safety. Ask an administrator to check it.")
    if any(phrase in text for phrase in ("authentication failed", "could not read username",
                                         "terminal prompts disabled", "invalid username or password")):
        return "This repository is private, so the server can't read it from this address."
    if branch and ("remote branch" in text and "not found" in text or "couldn't find remote ref" in text):
        return f"The repository has no branch called {branch}. Leave the branch empty to use its default."
    if "repository not found" in text or "not found" in text and "remote" in text or "does not appear to be a git repository" in text:
        return "No repository at that address, or it's private. Check the address."
    if "could not resolve host" in text or "name or service not known" in text or "temporary failure in name resolution" in text:
        return "That address doesn't exist (the server can't find its host). Check for a typo."
    if "returned error: 30" in text or "redirect" in text:
        return ("The Git host answered with a redirect (the repository may have moved). "
                "Use the repository's current address, ending in .git.")
    if "connection timed out" in text or "timed out" in text or "connection refused" in text or "no route to host" in text:
        return "The server couldn't reach that Git host. It may be down, or blocked from this server."
    if (re.search(r"returned error: 5\d\d", text) or "connection reset" in text or "recv failure" in text
            or "unexpected disconnect" in text or "early eof" in text or "remote end hung up" in text):
        return ("The Git host broke off the connection or had a problem of its own (it may be busy or "
                "down for a moment). WebManager tries again at the next check.")
    return ""


def test_repository_access(url: str, branch: str | None = None, timeout: int = 25,
                           git_env: dict | None = None, git_options: list[str] | None = None) -> dict:
    """Can this server read the repository? {"ok", "message", "default_branch",
    "branches"} (at most 20 branch names). Never raises. With git_options
    (from check_repository_host, for people who aren't super admins) Git runs
    with them and Git's own error output is never shown, only a plain
    explanation or a generic message."""
    try:
        result = subprocess.run(
            # HEAD (which branch is the default) and every branch. Not --heads: it
            # would filter out HEAD and match no branch called "HEAD".
            ["git", *(git_options or ()), "-c", "protocol.file.allow=never", "ls-remote", "--symref", "--", url, "HEAD", "refs/heads/*"],
            capture_output=True, text=True, timeout=timeout, check=False, env=_git_environment(git_env),
        )
    except FileNotFoundError:
        return {"ok": False, "message": "Git isn't installed on this server. Ask an administrator.",
                "default_branch": None, "branches": []}
    except subprocess.TimeoutExpired:
        return {"ok": False, "message": "The Git host didn't answer in time. It may be down, or blocked from this server.",
                "default_branch": None, "branches": []}
    except OSError as exc:
        return {"ok": False, "message": f"Git couldn't run: {exc}", "default_branch": None, "branches": []}
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        fallback = GENERIC_GIT_ERROR if git_options is not None else detail[-400:] or "Git couldn't read it."
        return {"ok": False, "message": explain_git_error(detail, url, branch) or fallback,
                "default_branch": None, "branches": []}
    default_branch, branches = None, []
    for line in result.stdout.splitlines():
        if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
            default_branch = line[len("ref: refs/heads/"):-len("\tHEAD")]
        elif "\trefs/heads/" in line:
            branches.append(line.split("\trefs/heads/", 1)[1])
    if branch and branches and branch not in branches:
        return {"ok": False, "message": f"The repository has no branch called {branch}. "
                f"Its branches: {', '.join(branches[:8])}.", "default_branch": default_branch, "branches": branches[:20]}
    if not branches and default_branch is None:
        return {"ok": False, "message": "The repository is empty: push something to it first.",
                "default_branch": None, "branches": []}
    return {"ok": True, "message": "Connected. This server can read the repository.",
            "default_branch": default_branch, "branches": branches[:20]}


def deploy_key_paths(home: Path) -> tuple[Path, Path]:
    return home / ".ssh" / "id_ed25519", home / ".ssh" / "id_ed25519.pub"


def create_deploy_key(home: Path) -> str:
    """Make the server's SSH key (ed25519, no passphrase) if it has none, the
    one Git uses to read private repositories. Returns the public key."""
    private, public = deploy_key_paths(home)
    if public.is_file():
        return public.read_text(encoding="utf-8").strip()
    private.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(private.parent, 0o700)
    try:
        result = subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "webmanager-deploy-key", "-f", str(private)],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"Could not make a key: {exc}") from exc
    if result.returncode != 0 or not public.is_file():
        raise GitError((result.stderr or "ssh-keygen failed.").strip()[-300:])
    os.chmod(private, 0o600)
    return public.read_text(encoding="utf-8").strip()


def display_repo_url(url: str) -> str:
    if SCP_STYLE_RE.fullmatch(url):
        return url
    parsed = urlparse(url)
    hostname = parsed.hostname or ""
    if parsed.port:
        hostname = f"{hostname}:{parsed.port}"
    return urlunparse((parsed.scheme, hostname, parsed.path, "", "", ""))


def repository_key(url: str) -> str:
    """One spelling for a repository however its address is written:
    https://github.com/You/Site.git, git@github.com:You/Site.git and
    ssh://git@github.com/You/Site all give "github.com/you/site". For telling
    whether two addresses are the same repository, never for cloning."""
    url = (url or "").strip()
    if SCP_STYLE_RE.fullmatch(url):
        host, path = url.split(":", 1)
        host = host.rsplit("@", 1)[-1]
    else:
        parsed = urlparse(url)
        host, path = parsed.hostname or "", parsed.path
    path = path.strip("/")
    if path.lower().endswith(".git"):
        path = path[:-4]
    return f"{host}/{path}".lower()


def repo_name_from_url(url: str) -> str:
    path = url.split(":", 1)[1] if SCP_STYLE_RE.fullmatch(url) else urlparse(url).path
    name = Path(path.rstrip("/")).name
    if name.lower().endswith(".git"):
        name = name[:-4]
    return name or "repository"


def clone_repository(
    url: str,
    target: Path,
    branch: str | None = None,
    validate_staging=None,
    max_bytes: int | None = None,
    git_env: dict | None = None,
    git_options: list[str] | None = None,
):
    """Clone into target (replacing it once the clone checks out). With
    git_options (from check_repository_host) Git runs with them and its own
    error output isn't passed on, as in test_repository_access."""
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.parent / f".{target.name}.clone-{uuid.uuid4().hex}"
    backup = target.parent / f".{target.name}.backup-{uuid.uuid4().hex}"

    command = [
        "git",
        *(git_options or ()),
        "-c",
        "protocol.file.allow=never",
        "clone",
        "--depth",
        "1",
        "--no-tags",
    ]
    if branch:
        command.extend(("--branch", branch, "--single-branch"))
    command.extend(("--", url, str(staging)))

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
            env=_git_environment(git_env),
        )
    except FileNotFoundError as exc:
        raise GitError("Git is not installed or is not available on PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError("The repository clone timed out after 3 minutes.") from exc
    except OSError as exc:
        raise GitError(f"Could not run Git: {exc}") from exc
    finally:
        if "result" not in locals() or result.returncode != 0:
            try:
                _remove_path(staging)
            except OSError:
                pass

    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        fallback = GENERIC_GIT_ERROR if git_options is not None else detail[-1200:] or "Git clone failed."
        raise GitError(explain_git_error(detail, url, branch) or fallback)

    _scrub_remote_credentials(staging, url)
    if max_bytes:
        size = _tree_size(staging, max_bytes)
        if size > max_bytes:
            _remove_path(staging)
            raise GitError(
                f"The repository is larger than the {max_bytes // 1048576} MB limit "
                "for this server. Publish only the built site, or ask an administrator "
                "to raise WEBMANAGER_MAX_REPOSITORY_MB."
            )

    if validate_staging is not None:
        try:
            validate_staging(staging)
        except GitError:
            _remove_path(staging)
            raise
        except Exception as exc:
            _remove_path(staging)
            raise GitError(f"Repository validation failed: {exc}") from exc

    activate_repository(staging, target, backup=backup)


def owner_git_options(database, user_id, url: str, lan_hosts="") -> list[str] | None:
    """For a source owned by user_id: None for super admins (Git runs as it
    always has), else check_repository_host's options (raises GitError)."""
    row = database.execute("SELECT is_admin FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is not None and row["is_admin"]:
        return None
    return check_repository_host(url, lan_hosts)


def _tree_size(path: Path, stop_after: int) -> int:
    """Sum file sizes under path, stopping early once stop_after is exceeded."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
            if total > stop_after:
                return total
    return total


def _git_environment(extra: dict | None = None):
    """Never let Git block on an interactive credential or host-key prompt.
    ``extra`` adds variables, such as a GitHub token scoped to github.com
    (github.git_auth_env), so it never appears on a command line."""
    environment = os.environ.copy()
    if extra:
        environment.update(extra)
    environment["GIT_TERMINAL_PROMPT"] = "0"
    environment.setdefault("GIT_ASKPASS", "echo")
    # accept-new: the first connection to a Git host (github.com…) learns its
    # key instead of failing; a host whose known key changed is still refused.
    environment.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new")
    return environment


def _scrub_remote_credentials(repository: Path, url: str):
    """Remove any user:token@ credentials Git saved into .git/config."""
    clean = display_repo_url(url)
    if clean == url:
        return
    try:
        subprocess.run(
            ("git", "-C", str(repository), "remote", "set-url", "origin", clean),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=_git_environment(),
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def activate_repository(staging: Path, target: Path, backup: Path | None = None):
    if not staging.is_dir():
        raise GitError("The staged repository update is missing.")
    backup = backup or target.parent / f".{target.name}.backup-{uuid.uuid4().hex}"
    try:
        if target.exists() or target.is_symlink():
            target.rename(backup)
        staging.rename(target)
    except OSError as exc:
        try:
            _remove_path(staging)
        except OSError:
            pass
        if backup.exists() and not target.exists():
            try:
                backup.rename(target)
            except OSError as restore_exc:
                raise GitError(
                    f"Could not activate or restore the repository: {restore_exc}"
                ) from restore_exc
        raise GitError(f"Could not activate the refreshed repository: {exc}") from exc
    else:
        try:
            _remove_path(backup)
        except OSError:
            pass


def repository_commit(path: Path) -> str:
    try:
        result = subprocess.run(
            ("git", "-C", str(path), "rev-parse", "HEAD"),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=_git_environment(),
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"Could not read the repository revision: {exc}") from exc
    commit = result.stdout.strip().lower()
    if result.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise GitError(
            (result.stderr or result.stdout).strip()[-1200:]
            or "Could not read the repository revision."
        )
    return commit


def remove_repository_path(path: Path):
    _remove_path(path)


def _remove_path(path: Path):
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def find_index_folders(repository_path: Path) -> list[dict]:
    matches = []
    for current_name, dirs, files in os.walk(repository_path):
        current = Path(current_name)
        dirs[:] = sorted(
            directory
            for directory in dirs
            if directory not in IGNORED_FOLDERS and not directory.startswith(".")
        )
        lower_files = {filename.lower(): filename for filename in files}
        index_name = next((lower_files[name] for name in INDEX_NAMES if name in lower_files), None)
        if not index_name:
            continue

        relative = current.relative_to(repository_path)
        folder = "." if relative == Path(".") else relative.as_posix()
        matches.append(
            {
                "folder": folder,
                "index_file": index_name,
                "depth": 0 if folder == "." else len(PurePosixPath(folder).parts),
            }
        )

    matches.sort(key=lambda item: (item["depth"], item["folder"].lower()))
    return matches


def resolve_folder(repository_path: Path, folder: str) -> Path:
    relative = PurePosixPath(folder or ".")
    if relative.is_absolute() or ".." in relative.parts:
        raise GitError("Invalid repository folder.")

    root = repository_path.resolve()
    selected = (root / Path(*relative.parts)).resolve()
    if selected != root and root not in selected.parents:
        raise GitError("Selected folder is outside the repository.")
    if not selected.is_dir():
        raise GitError("Selected folder no longer exists.")
    return selected
