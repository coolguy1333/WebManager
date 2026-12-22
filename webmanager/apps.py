"""App hosting: run a repository as a container behind WebManager's Nginx.

See docs/APP_HOSTING.md for the contract an app repository must follow.

Pieces in this module:
- ``load_manifest`` validates ``webmanager.json`` next to a ``Dockerfile``.
- ``encrypt_env`` / ``decrypt_env`` keep dashboard-edited variables
  encrypted at rest (key derived from WebManager's SECRET_KEY).
- ``ContainerRuntime`` wraps the docker/podman CLI with hardened defaults.
"""

import base64
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken

from . import peer_http

MANIFEST_NAME = "webmanager.json"
DOCKERFILE_NAME = "Dockerfile"
CONTAINER_PORT = 8080
DATA_MOUNT = "/data"
RESERVED_VARIABLES = {
    "PORT",
    "HOST",
    "DATA_DIR",
    "PUBLIC_URL",
    "TRUST_PROXY",
    "WEBMANAGER_APP_ID",
}
VARIABLE_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
HEALTH_PATH_RE = re.compile(r"^/[A-Za-z0-9._~!$&'()*+,;=:@/%-]{0,199}$")
MAX_MANIFEST_BYTES = 64 * 1024
MAX_VARIABLES = 100
MAX_VALUE_LENGTH = 8192
MIN_MEMORY_MB = 64
MAX_MEMORY_MB = 4096
MIN_CPUS = 0.1
DEFAULT_PIDS_LIMIT = 256
MIN_PIDS = 16
MAX_PIDS = 8192
IGNORED_FOLDERS = {".git", "node_modules", ".venv", "venv", "__pycache__", "vendor"}
BACKUPS_TO_KEEP = 3


class AppError(ValueError):
    """A problem with an app's repository, settings, or container."""


# Progress chatter BuildKit prints for every step, including the ones that worked.
_BUILD_NOISE_RE = re.compile(
    r"^#\d+ (?:DONE|CACHED|\[internal\]|transferring|resolve|sha256:|extracting|exporting|writing|naming|unpacking)"
)
_BUILD_ERROR_RE = re.compile(r"^ERROR: (?:failed to build: )?(?:failed to solve: )?(.+)$")


def summarize_build_failure(output: str, limit: int = 1500) -> tuple[str, str]:
    """(one-line reason, tidy output) for a failed image build: the reason
    goes first so it shows in the short 'needs attention' summary, and the
    output keeps the failing step instead of the progress noise before it."""
    lines = [line.rstrip() for line in (output or "").splitlines()]
    reason = ""
    for line in reversed(lines):
        match = _BUILD_ERROR_RE.match(line.strip())
        if match:
            reason = match.group(1).strip()[:400]
            break
    tidy = "\n".join(line for line in lines if line.strip() and not _BUILD_NOISE_RE.match(line))
    if len(tidy) > limit:
        tidy = tidy[-limit:]
        tidy = tidy[tidy.find("\n") + 1:] if "\n" in tidy else tidy  # start on a whole line
    return reason, tidy


def readable_build_context(context: Path):
    """Give the files an image is built from the permissions a normal
    checkout has (644, and 755 for folders and executables).

    WebManager checks repositories out with a private umask (640/750), and
    Docker copies files into the image with those modes, owned by root: an
    app that runs as a non-root user (as it should) then can't read its own
    code. The checkout stays private on the server: the folders above it
    are closed to other users. Git ignores these bits, so nothing shows as
    a local change.

    Only ever touches an app's own folder: it refuses anything that isn't a
    folder with a Dockerfile at least two levels below / (so never /, /srv
    or the current directory of a process started from /), and it doesn't
    cross into other filesystems or follow symlinks. Raises AppError."""
    try:
        context = Path(context).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise AppError(f"The app folder {context} doesn't exist.") from exc
    if len(context.parts) < 3 or not context.is_dir() or not (context / DOCKERFILE_NAME).is_file():
        raise AppError(f"{context} isn't an app folder (no {DOCKERFILE_NAME}); it was left as it is.")
    device = context.stat().st_dev

    def widen(path, extra):
        mode = os.lstat(path).st_mode
        if mode & extra != extra:
            os.chmod(path, mode | extra)

    for root, directories, files in os.walk(context):
        kept = []
        for name in directories:
            path = os.path.join(root, name)
            if os.path.islink(path) or os.lstat(path).st_dev != device:
                continue
            widen(path, 0o055)
            kept.append(name)
        directories[:] = kept
        for name in files:
            path = os.path.join(root, name)
            if os.path.islink(path):
                continue
            mode = os.lstat(path).st_mode
            widen(path, 0o044 | (0o011 if mode & 0o100 else 0))
    widen(context, 0o055)


_NETWORK_FAILURE_RE = re.compile(
    r"temporary error|temporary failure|could not resolve|EAI_AGAIN|ENOTFOUND|getaddrinfo"
    r"|name or service not known|network is unreachable|i/o timeout|failed to fetch",
    re.IGNORECASE,
)


def network_failure_hint(output: str) -> str:
    """A plain explanation when a build failed because it couldn't reach the
    internet (package downloads, name lookups), or "" otherwise."""
    if not _NETWORK_FAILURE_RE.search(output or ""):
        return ""
    return (
        "The build couldn't reach the internet: looking up or downloading packages failed. "
        "Try again in a minute; if it keeps failing, tell an administrator. (For them: when the "
        "server's DNS server is on the local network, webmanager-enable-apps --refresh-firewall "
        "lets apps reach it.)"
    )


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def load_manifest(folder: Path, default_memory_mb: int = 256) -> dict:
    """Read and validate ``webmanager.json`` in ``folder``.

    Returns a normalised manifest. Raises AppError with a message that tells
    the app author exactly what to fix.
    """
    folder = Path(folder)
    dockerfile = folder / DOCKERFILE_NAME
    manifest_path = folder / MANIFEST_NAME
    if not dockerfile.is_file() or dockerfile.is_symlink():
        raise AppError(f"{DOCKERFILE_NAME} is missing from this folder.")
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise AppError(f"{MANIFEST_NAME} is missing from this folder.")
    if (folder / ".env").exists():
        raise AppError(
            "This folder contains a .env file. Remove it from the repository and set "
            "those values in WebManager instead; secrets must never be committed."
        )
    if manifest_path.stat().st_size > MAX_MANIFEST_BYTES:
        raise AppError(f"{MANIFEST_NAME} is larger than 64 KB.")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppError(f"{MANIFEST_NAME} is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise AppError(f"{MANIFEST_NAME} must contain a JSON object.")
    if raw.get("type") != "app":
        raise AppError(f'{MANIFEST_NAME} must include "type": "app".')

    health = raw.get("health")
    if not isinstance(health, str) or not HEALTH_PATH_RE.fullmatch(health):
        raise AppError('"health" must be a path such as "/health".')

    memory = raw.get("memory_mb", default_memory_mb)
    if not isinstance(memory, int) or isinstance(memory, bool) or not (
        MIN_MEMORY_MB <= memory <= MAX_MEMORY_MB
    ):
        raise AppError(f'"memory_mb" must be a whole number from {MIN_MEMORY_MB} to {MAX_MEMORY_MB}.')

    variables = raw.get("env", [])
    if not isinstance(variables, list) or len(variables) > MAX_VARIABLES:
        raise AppError(f'"env" must be a list of at most {MAX_VARIABLES} settings.')
    normalised = []
    seen = set()
    for index, entry in enumerate(variables, start=1):
        if not isinstance(entry, dict):
            raise AppError(f"env entry {index} must be an object.")
        name = entry.get("name")
        if not isinstance(name, str) or not VARIABLE_NAME_RE.fullmatch(name):
            raise AppError(f"env entry {index}: name must be UPPER_SNAKE_CASE.")
        if name in RESERVED_VARIABLES:
            raise AppError(f"{name} is set by WebManager and can't be listed in env.")
        if name in seen:
            raise AppError(f"{name} is listed more than once.")
        seen.add(name)
        description = entry.get("description", "")
        default = entry.get("default")
        choices = entry.get("choices")
        if not isinstance(description, str) or len(description) > 500:
            raise AppError(f"{name}: description must be text up to 500 characters.")
        if default is not None and (
            not isinstance(default, str)
            or len(default) > MAX_VALUE_LENGTH
            or any(ch in default for ch in ("\n", "\r", "\x00"))
        ):
            raise AppError(f"{name}: default must be a single-line string.")
        if choices is not None:
            if (
                not isinstance(choices, list)
                or not choices
                or len(choices) > 50
                or not all(
                    isinstance(choice, str)
                    and choice
                    and len(choice) <= 200
                    and not any(ch in choice for ch in ("\n", "\r", "\x00"))
                    for choice in choices
                )
            ):
                raise AppError(f"{name}: choices must be a list of non-empty strings.")
            if default is not None and default not in choices:
                raise AppError(f"{name}: default must be one of the choices.")
        for flag in ("secret", "required"):
            if flag in entry and not isinstance(entry[flag], bool):
                raise AppError(f"{name}: {flag} must be true or false.")
        normalised.append(
            {
                "name": name,
                "description": description,
                "secret": bool(entry.get("secret", False)),
                "required": bool(entry.get("required", False)),
                "default": default,
                "choices": choices,
            }
        )
    return {"type": "app", "health": health, "memory_mb": memory, "env": normalised}


def find_app_folders(repository_root: Path, max_depth: int = 4, include_incomplete: bool = False) -> list[dict]:
    """Folders containing both a Dockerfile and webmanager.json. With
    include_incomplete, also folders with only a Dockerfile (their "error"
    says webmanager.json is missing, and "needs_manifest" is True)."""
    root = Path(repository_root)
    found = []
    if not root.is_dir():
        return found
    for current, dirs, files in os.walk(root):
        relative = Path(current).relative_to(root)
        depth = 0 if relative == Path(".") else len(relative.parts)
        dirs[:] = sorted(
            d for d in dirs if d not in IGNORED_FOLDERS and not d.startswith(".") and depth < max_depth
        )
        if MANIFEST_NAME in files and DOCKERFILE_NAME in files:
            folder = "." if relative == Path(".") else relative.as_posix()
            try:
                manifest = load_manifest(Path(current))
                error = None
            except AppError as exc:
                manifest, error = None, str(exc)
            found.append({"folder": folder, "manifest": manifest, "error": error})
        elif include_incomplete and DOCKERFILE_NAME in files:
            folder = "." if relative == Path(".") else relative.as_posix()
            found.append({
                "folder": folder, "manifest": None, "needs_manifest": True,
                "error": f"It has a {DOCKERFILE_NAME} but no {MANIFEST_NAME}, which tells WebManager how to run it.",
            })
    return found


# ---------------------------------------------------------------------------
# Encrypted variables
# ---------------------------------------------------------------------------


def _fernet(secret_key: str) -> Fernet:
    digest = hashlib.sha256(b"webmanager-app-env:" + str(secret_key).encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_env(values: dict, secret_key: str) -> str:
    payload = json.dumps(values, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return _fernet(secret_key).encrypt(payload).decode("ascii")


def decrypt_env(token: str | None, secret_key: str) -> dict:
    if not token:
        return {}
    try:
        data = json.loads(_fernet(secret_key).decrypt(token.encode("ascii")))
    except (InvalidToken, ValueError) as exc:
        raise AppError(
            "Saved app settings could not be decrypted (was the WebManager secret key "
            "changed?). Re-enter them under Variables."
        ) from exc
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def validate_value(name: str, value: str, variable: dict) -> str | None:
    """Return an error message for an unacceptable value, else None."""
    if len(value) > MAX_VALUE_LENGTH:
        return f"{name} is longer than {MAX_VALUE_LENGTH} characters."
    if any(ch in value for ch in ("\n", "\r", "\x00")):
        return f"{name} can't contain line breaks."
    if variable.get("choices") and value and value not in variable["choices"]:
        return f"{name} must be one of: {', '.join(variable['choices'])}."
    return None


def effective_env(manifest: dict, stored: dict, *, app_id: int, public_url: str) -> tuple[dict, list]:
    """Build the container environment. Returns (env, missing_required_names)."""
    env = {}
    missing = []
    for variable in manifest["env"]:
        value = stored.get(variable["name"])
        if value in (None, "") and variable["default"] is not None:
            value = variable["default"]
        if value in (None, ""):
            if variable["required"]:
                missing.append(variable["name"])
            continue
        env[variable["name"]] = value
    env.update(
        {
            "PORT": str(CONTAINER_PORT),
            "HOST": "0.0.0.0",  # noqa: S104 - inside the container only
            "DATA_DIR": DATA_MOUNT,
            "PUBLIC_URL": public_url,
            "TRUST_PROXY": "true",
            "WEBMANAGER_APP_ID": str(app_id),
        }
    )
    return env, missing


# ---------------------------------------------------------------------------
# Container runtime
# ---------------------------------------------------------------------------


_ADD_RE = re.compile(r"^\s*ADD\s+(.*)$", re.IGNORECASE | re.DOTALL)
_REMOTE_SOURCE_RE = re.compile(r"^(?:https?://|git://|ssh://|git@)", re.IGNORECASE)


def _remote_add_sources(dockerfile_text: str) -> list[str]:
    """The web and Git addresses a Dockerfile's ADD instructions download from."""
    sources = []
    logical = ""
    for raw in dockerfile_text.splitlines():
        line = raw.rstrip()
        if not logical and line.lstrip().startswith("#"):
            continue
        if line.endswith("\\") or line.endswith("`"):
            logical += line[:-1] + " "
            continue
        logical += line
        match = _ADD_RE.match(logical)
        logical = ""
        if not match:
            continue
        body = match.group(1).strip()
        if body.startswith("["):  # ADD ["source", "destination"]
            try:
                words = [str(word) for word in json.loads(body)]
            except ValueError:
                words = body.strip("[]").replace(",", " ").replace('"', " ").split()
        else:
            words = [word.strip("\"'") for word in body.split()]
        sources += [word for word in words if _REMOTE_SOURCE_RE.match(word)]
    return sources


def check_build_downloads(context: Path) -> None:
    """Refuse a Dockerfile whose ADD downloads from this server or a private
    network address. Raises AppError.

    The container runtime itself fetches those addresses while building,
    outside the firewall that keeps running apps on the internet only, and
    saves the answer into the image, which the app can then serve: a way to
    read things on the server's own network. Addresses on the internet are
    fine. (RUN steps are not checked here: they run in a container, behind
    that firewall.)"""
    try:
        text = (Path(context) / DOCKERFILE_NAME).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return  # the build itself reports a missing Dockerfile
    for source in _remote_add_sources(text):
        if source.lower().startswith("git@"):
            host = source.split("@", 1)[1].split(":", 1)[0]
        else:
            host = urlsplit(source).hostname or ""
        host = host.strip("[]").rstrip(".").lower()
        shown = source[:120]
        if not host:
            raise AppError(f"The {DOCKERFILE_NAME} has an ADD with an address that has no host: {shown}")
        refused = AppError(
            f"The {DOCKERFILE_NAME} downloads from {host} (ADD {shown}), which is this server or a "
            "private network address. Apps may only download from the internet while building."
        )
        if host == "localhost" or host.endswith(".localhost"):
            raise refused
        try:
            addresses = {ipaddress.ip_address(host)}
        except ValueError:
            try:
                addresses = {
                    ipaddress.ip_address(info[4][0].split("%", 1)[0])
                    for info in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
                }
            except (socket.gaierror, UnicodeError, OSError, ValueError):
                continue  # the name doesn't exist: the build fails on it by itself
        for address in addresses:
            if address.version == 6 and address.ipv4_mapped:
                address = address.ipv4_mapped
            if not address.is_global:
                raise refused


BUILDER_PREFIX = "webmanager-build-"
# After the limited builder couldn't be started, builds go back to the plain
# one for this long before it is tried again (keyed by builder name).
BUILDER_RETRY_SECONDS = 3600
_builder_failed_at: dict[str, float] = {}
_BUILD_STEP_RE = re.compile(r"^#\d+ \[", re.MULTILINE)
_OUT_OF_MEMORY_RE = re.compile(r"exit code: 137|\bOOM\b|out of memory|\bKilled\b", re.IGNORECASE)


def default_build_limits(memory_mb=None, cpus=None) -> tuple[int, float]:
    """What all image builds together may use: (memory in MB, CPU cores); 0
    means no limit. Left to WebManager (None), builds get 60% of the machine's
    memory (at least 1024 MB, never more than it has) and all but half a core
    (at least one), so a heavy or runaway build can't starve the running apps."""
    try:
        total_mb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // (1024 * 1024)
    except (ValueError, OSError, AttributeError):
        total_mb = 0
    cores = os.cpu_count() or 1
    if memory_mb is None:
        memory_mb = max(1024, total_mb * 60 // 100) if total_mb else 0
    if cpus is None:
        cpus = max(1.0, cores - 0.5) if cores > 1 else 0.0
    # Never more than the machine has (a setting copied from a bigger server).
    memory_mb = min(int(memory_mb), total_mb) if total_mb else int(memory_mb)
    return max(0, memory_mb), max(0.0, min(float(cpus), float(cores)))


def out_of_memory_hint(output: str, memory_mb: int) -> str:
    """A plain explanation when a limited build was stopped for using too
    much memory, or "" otherwise."""
    if not memory_mb or not _OUT_OF_MEMORY_RE.search(output or ""):
        return ""
    return (
        f"The build was probably stopped for using too much memory: builds on this server may use "
        f"{memory_mb} MB together. Make the build lighter, or ask an administrator to raise "
        "WEBMANAGER_APP_BUILD_MEMORY_MB (System > Settings)."
    )


class ContainerRuntime:
    """Thin wrapper around the docker/podman CLI with hardened defaults."""

    def __init__(self, binary: str, work_dir: Path, logger=None, build_limits=(0, 0.0),
                 builder_prefix: str = BUILDER_PREFIX):
        self.binary = binary
        self.work_dir = Path(work_dir)
        self.logger = logger
        # (memory in MB, CPU cores) for image builds; 0 = no limit.
        self.build_limits = build_limits
        self.builder_prefix = builder_prefix

    @staticmethod
    def detect(configured: str = "") -> str | None:
        candidates = [configured] if configured else ["docker", "podman"]
        for candidate in candidates:
            found = shutil.which(candidate) or (candidate if Path(candidate).is_file() else None)
            if found:
                return found
        return None

    # names -----------------------------------------------------------------
    @staticmethod
    def container_name(site_id: int, suffix: str = "") -> str:
        return f"webmanager-app-{site_id}{suffix}"

    @staticmethod
    def volume_name(site_id: int) -> str:
        return f"webmanager-app-{site_id}-data"

    @staticmethod
    def image_name(site_id: int, tag: str) -> str:
        safe = re.sub(r"[^a-z0-9_.-]", "", tag.lower())[:64] or "latest"
        return f"webmanager-app-{site_id}:{safe}"

    # helpers ---------------------------------------------------------------
    def _run(self, arguments, timeout=60, check=True, env=None):
        try:
            result = subprocess.run(
                [self.binary, *arguments],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                env=env,
            )
        except FileNotFoundError as exc:
            raise AppError(f"{self.binary} is not installed.") from exc
        except subprocess.TimeoutExpired as exc:
            raise AppError(f"{Path(self.binary).name} {arguments[0]} timed out after {timeout} seconds.") from exc
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[-1500:]
            raise AppError(detail or f"{Path(self.binary).name} {arguments[0]} failed.")
        return result

    def available(self) -> tuple[bool, str]:
        try:
            result = self._run(["info", "--format", "{{.ServerVersion}}"], timeout=8, check=False)
        except AppError as exc:
            return False, str(exc)
        if result.returncode != 0:
            return False, (result.stderr or result.stdout).strip()[-300:] or "Container runtime is not reachable."
        return True, result.stdout.strip()

    # images ----------------------------------------------------------------
    def image_exists(self, image: str) -> bool:
        return self._run(["image", "inspect", image], timeout=30, check=False).returncode == 0

    def build(self, site_id: int, context: Path, tag: str, log_path: Path | None = None) -> str:
        image = self.image_name(site_id, tag)
        readable_build_context(context)
        check_build_downloads(context)
        plain = ["build", "--label", f"webmanager.app={site_id}", "-t", image, str(context)]
        builder = self.limited_builder()
        result = None
        if builder:
            result = self._run(
                ["buildx", "build", "--builder", builder, "--load", "--progress", "plain", *plain[1:]],
                timeout=900, check=False, env=self._builder_env(),
            )
            if result.returncode != 0 and not _BUILD_STEP_RE.search((result.stderr or "") + (result.stdout or "")):
                # Not one build step ran: the builder itself is the problem,
                # not this app. Build the way it was always done.
                self._builder_unusable(builder, (result.stderr or result.stdout or "").strip()[-300:])
                builder, result = None, None
        if result is None:
            result = self._run(plain, timeout=900, check=False)
        if log_path is not None:
            try:
                with open(log_path, "a", encoding="utf-8") as handle:
                    handle.write(f"\n--- build {image} ---\n{result.stdout}{result.stderr}\n")
            except OSError:
                pass
        if result.returncode != 0:
            output = (result.stderr or "") + "\n" + (result.stdout or "")
            reason, tail = summarize_build_failure(output)
            hint = network_failure_hint(output) or (
                out_of_memory_hint(output, self.build_limits[0]) if builder else "")
            tail = f"{hint}\n{tail}" if hint else tail
            raise AppError(f"The app image failed to build: {reason}\n{tail}" if reason else f"The app image failed to build:\n{tail}")
        return image

    # the limited builder ----------------------------------------------------
    def _builder_env(self) -> dict:
        """Where the build tool keeps its list of builders: in WebManager's
        own data folder, which the service may write (its home may not be)."""
        return {**os.environ, "BUILDX_CONFIG": str(self.work_dir / "buildx")}

    def builder_name(self) -> str:
        """"" when builds aren't limited. The limits are in the name, so
        changing them makes a new builder."""
        memory_mb, cpus = self.build_limits
        if not (memory_mb or cpus) or Path(self.binary).name != "docker":
            return ""
        return f"{self.builder_prefix}{int(memory_mb)}m-{int(round(cpus * 100))}c"

    def _builder_unusable(self, name: str, why: str):
        _builder_failed_at[name] = time.monotonic()
        if self.logger is not None:
            self.logger.warning(
                "The limited image builder %s can't be used (%s); app images are built without "
                "memory and CPU limits for now.", name, why or "no details",
            )

    def limited_builder(self) -> str:
        """The name of a builder that holds every build step to the build
        limits, started when needed, or "" to build the plain way (no limits
        set, not Docker, or the builder can't be started here). Never raises.

        Docker's own builder ignores memory and CPU options, so a limited
        build runs in a builder container that has them. As a container on
        the app network it also sits behind the app firewall."""
        name = self.builder_name()
        if not name:
            return ""
        failed_at = _builder_failed_at.get(name)
        if failed_at is not None and time.monotonic() - failed_at < BUILDER_RETRY_SECONDS:
            return ""
        env = self._builder_env()
        try:
            (self.work_dir / "buildx").mkdir(parents=True, exist_ok=True)
            if self._run(["buildx", "inspect", name], timeout=30, check=False, env=env).returncode != 0:
                self._remove_other_builders(name, env)
                memory_mb, cpus = self.build_limits
                options = []
                if memory_mb:
                    options += ["--driver-opt", f"memory={memory_mb}m", "--driver-opt", f"memory-swap={memory_mb}m"]
                if cpus:
                    options += ["--driver-opt", "cpu-period=100000",
                                "--driver-opt", f"cpu-quota={int(round(cpus * 100000))}"]
                self._run(["buildx", "create", "--name", name, "--driver", "docker-container", *options],
                          timeout=60, env=env)
            # Starts it (and downloads the builder image the first time).
            self._run(["buildx", "inspect", "--bootstrap", name], timeout=300, env=env)
        except (AppError, OSError) as exc:
            self._builder_unusable(name, str(exc)[-300:])
            return ""
        _builder_failed_at.pop(name, None)
        return name

    def prune_builder_cache(self, aggressive: bool = False):
        """Clear the limited builder's build cache (all of it, or what is
        older than a day). The output, or None when there is no such builder."""
        name = self.builder_name()
        if not name:
            return None
        env = self._builder_env()
        if self._run(["buildx", "inspect", name], timeout=30, check=False, env=env).returncode != 0:
            return None
        result = self._run(
            ["buildx", "prune", "--builder", name, "-f", *([] if aggressive else ["--filter", "until=24h"])],
            timeout=600, check=False, env=env,
        )
        return result.stdout if result.returncode == 0 else None

    def _remove_other_builders(self, keep: str, env):
        """Builders made for limits that have since been changed."""
        listing = self._run(["buildx", "ls"], timeout=30, check=False, env=env)
        for line in (listing.stdout or "").splitlines():
            other = line.split(" ", 1)[0].rstrip("*")
            if other.startswith(self.builder_prefix) and other != keep and line[:1] not in (" ", "\t"):
                self._run(["buildx", "rm", "-f", other], timeout=60, check=False, env=env)

    def remove_images(self, site_id: int, keep: str | None = None):
        result = self._run(
            ["images", "--filter", f"label=webmanager.app={site_id}", "--format", "{{.Repository}}:{{.Tag}}"],
            timeout=30,
            check=False,
        )
        for image in result.stdout.split():
            if image != keep:
                self._run(["rmi", "-f", image], timeout=60, check=False)

    # containers ------------------------------------------------------------
    def inspect(self, name: str, timeout: int = 30) -> dict | None:
        result = self._run(["inspect", "--type", "container", name], timeout=timeout, check=False)
        if result.returncode != 0:
            return None
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError:
            return None
        return data[0] if data else None

    def status(self, name: str) -> str | None:
        info = self.inspect(name)
        return info["State"]["Status"] if info else None

    @staticmethod
    def limits_of(info: dict | None) -> tuple[int | None, float | None, int | None]:
        """(memory MB, CPUs, process limit) a container actually has, from
        ``inspect``; None for anything the runtime doesn't report."""
        host = (info or {}).get("HostConfig") or {}
        memory = host.get("Memory")
        nano = host.get("NanoCpus")
        pids = host.get("PidsLimit")
        return (
            round(memory / 1048576) if memory else None,
            round(nano / 1e9, 2) if nano else None,
            int(pids) if pids and int(pids) > 0 else None,
        )

    def update_limits(self, name: str, *, memory_mb: int, cpus: float, pids_limit: int):
        """Change a running container's limits without restarting it. Memory
        and swap are set together (swap equals memory: none beyond the limit)."""
        self._run(
            [
                "update",
                "--memory", f"{memory_mb}m",
                "--memory-swap", f"{memory_mb}m",
                "--cpus", format_cpus(cpus),
                "--pids-limit", str(pids_limit),
                name,
            ],
            timeout=30,
        )

    def run(self, *, site_id, image, name, host_port, env, memory_mb, cpus, config_hash,
            pids_limit=DEFAULT_PIDS_LIMIT):
        """Start a hardened container. Variables go through a 0600 env-file so
        secrets never appear in the process list."""
        self.work_dir.mkdir(parents=True, exist_ok=True)
        descriptor, env_path = tempfile.mkstemp(prefix=".env-", dir=self.work_dir)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                for key, value in env.items():
                    handle.write(f"{key}={value}\n")
            os.chmod(env_path, 0o600)
            self._run(
                [
                    "run",
                    "--detach",
                    "--name", name,
                    "--label", f"webmanager.app={site_id}",
                    "--label", f"webmanager.config={config_hash}",
                    "--restart", "unless-stopped",
                    "--read-only",
                    "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
                    "--cap-drop", "ALL",
                    "--security-opt", "no-new-privileges",
                    "--memory", f"{memory_mb}m",
                    "--memory-swap", f"{memory_mb}m",
                    "--cpus", format_cpus(cpus),
                    "--pids-limit", str(pids_limit),
                    "--publish", f"127.0.0.1:{host_port}:{CONTAINER_PORT}",
                    "--volume", f"{self.volume_name(site_id)}:{DATA_MOUNT}",
                    "--env-file", env_path,
                    "--log-opt", "max-size=10m",
                    "--log-opt", "max-file=3",
                    image,
                ],
                timeout=120,
            )
        finally:
            Path(env_path).unlink(missing_ok=True)

    def stop(self, name: str, timeout: int = 10):
        if self.inspect(name):
            self._run(["stop", "--time", str(timeout), name], timeout=timeout + 30, check=False)

    def start(self, name: str):
        self._run(["start", name], timeout=60)

    def remove(self, name: str):
        self._run(["rm", "--force", name], timeout=60, check=False)

    def rename(self, old: str, new: str):
        self._run(["rename", old, new], timeout=30)

    def remove_volume(self, site_id: int):
        self._run(["volume", "rm", "--force", self.volume_name(site_id)], timeout=60, check=False)

    def logs(self, name: str, tail: int = 200, timeout: int = 30) -> str:
        result = self._run(["logs", "--tail", str(tail), "--timestamps", name], timeout=timeout, check=False)
        return (result.stdout + result.stderr).strip()

    def running_app_names(self) -> list[str]:
        """Names of every running WebManager app container, for stats_many()."""
        result = self._run(
            ["ps", "--filter", "label=webmanager.app", "--filter", "status=running", "--format", "{{.Names}}"],
            timeout=15,
            check=False,
        )
        return [name for name in result.stdout.split() if name]

    def stats_many(self, names: list[str]) -> dict[str, dict]:
        """One-shot CPU/memory/network snapshot for running containers, keyed by name.

        Uses a single ``docker stats`` call for all of them; missing/stopped
        containers are silently absent from the result.
        """
        if not names:
            return {}
        result = self._run(
            [
                "stats",
                "--no-stream",
                "--format",
                "{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}\t{{.NetIO}}\t{{.BlockIO}}\t{{.PIDs}}",
                *names,
            ],
            timeout=15,
            check=False,
        )
        if result.returncode != 0:
            return {}
        stats = {}
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) != 7:
                continue
            name, cpu, mem_usage, mem_percent, net_io, block_io, pids = fields
            mem_used, _, mem_limit = mem_usage.partition(" / ")
            net_rx, _, net_tx = net_io.partition(" / ")
            block_read, _, block_write = block_io.partition(" / ")
            stats[name] = {
                "cpu_percent": _parse_percent(cpu),
                "memory_percent": _parse_percent(mem_percent),
                "memory_used": mem_used.strip(),
                "memory_limit": mem_limit.strip(),
                "net_rx": net_rx.strip(),
                "net_tx": net_tx.strip(),
                "block_read": block_read.strip(),
                "block_write": block_write.strip(),
                "pids": int(pids) if pids.strip().isdigit() else None,
            }
        return stats

    def backup_data(self, name: str, destination: Path) -> Path | None:
        """Copy /data out of a (running or stopped) container as a tar file."""
        destination.mkdir(parents=True, exist_ok=True)
        target = destination / f"data-{time.strftime('%Y%m%d-%H%M%S')}.tar"
        try:
            with open(target, "wb") as handle:
                result = subprocess.run(
                    [self.binary, "cp", f"{name}:{DATA_MOUNT}", "-"],
                    stdout=handle,
                    stderr=subprocess.PIPE,
                    timeout=600,
                    check=False,
                )
        except (OSError, subprocess.TimeoutExpired):
            target.unlink(missing_ok=True)
            return None
        if result.returncode != 0:
            target.unlink(missing_ok=True)
            return None
        backups = sorted(destination.glob("data-*.tar"))
        for old in backups[:-BACKUPS_TO_KEEP]:
            old.unlink(missing_ok=True)
        return target

    def restore_data(self, volume_name: str, tar_path: Path):
        """Wipe and restore /data in a named volume from a tar file (as
        produced by backup_data()/docker cp), using a throwaway container -
        unlike backup_data(), this doesn't need the app's own container to
        exist yet, which is what makes replicating a stopped app's data
        possible."""
        tar_path = tar_path.resolve()
        self._run(
            [
                "run", "--rm",
                "--network", "none",
                "--security-opt", "no-new-privileges",
                "--volume", f"{volume_name}:{DATA_MOUNT}",
                "--volume", f"{tar_path.parent}:/backup:ro",
                "busybox",
                "sh", "-c",
                f"find {DATA_MOUNT} -mindepth 1 -delete; tar -xf /backup/{tar_path.name} -C /",
            ],
            timeout=300,
        )


def _parse_percent(text: str) -> float | None:
    try:
        return round(float(text.strip().rstrip("%")), 1)
    except ValueError:
        return None


def format_cpus(cpus: float) -> str:
    return format(round(float(cpus), 2), "g")


def config_hash(image: str, env: dict, host_port: int) -> str:
    """What makes a running container the wrong one and so means replacing it.
    Memory, CPU and process limits are not part of it: they are changed on the
    running container instead (see ``ContainerRuntime.update_limits``)."""
    payload = json.dumps([image, sorted(env.items()), host_port])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def legacy_config_hash(image: str, env: dict, memory_mb: int, cpus: float, host_port: int) -> str:
    """The label containers created before limits left the hash carry; used to
    recognise them as still current instead of replacing every app on update."""
    payload = json.dumps([image, sorted(env.items()), memory_mb, cpus, host_port])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def wait_until_healthy(host_port: int, path: str, timeout: float = 45.0, is_running=None) -> tuple[bool, str]:
    """Poll the app's health URL until it answers 2xx/3xx or time runs out."""
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{host_port}{path}"
    last = "no response"
    while time.monotonic() < deadline:
        if is_running is not None and not is_running():
            return False, "the container exited while starting"
        try:
            # Redirects are not followed: the app must not be able to point
            # this probe at another host. Answering with one counts as up.
            with peer_http.open_peer(urllib.request.Request(url), timeout=3) as response:  # noqa: S310 - fixed loopback URL
                if 200 <= response.status < 400:
                    return True, "healthy"
                last = f"HTTP {response.status}"
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                return True, "healthy"
            last = f"HTTP {exc.code}"
        except (urllib.error.URLError, OSError) as exc:
            last = str(getattr(exc, "reason", exc))
        time.sleep(0.5)
    return False, f"health check {path} failed ({last})"
