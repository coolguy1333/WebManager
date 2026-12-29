import functools
import re
import socket
from pathlib import Path


# Directives a user-edited static site config may use. Anything else is
# refused: an allow list, so a directive nobody thought about (a new module,
# a file writer, a proxy) can't slip in. These cover everything WebManager
# generates plus the usual static-site tweaks (redirects, headers, caching,
# compression, MIME types, directory listings).
ALLOWED_DIRECTIVES = frozenset({
    "absolute_redirect",
    "add_header",
    "allow",
    "autoindex",
    "autoindex_exact_size",
    "autoindex_format",
    "autoindex_localtime",
    "break",
    "charset",
    "charset_types",
    "chunked_transfer_encoding",
    "client_max_body_size",
    "default_type",
    "deny",
    "disable_symlinks",
    "error_page",
    "etag",
    "expires",
    "gzip",
    "gzip_comp_level",
    "gzip_disable",
    "gzip_min_length",
    "gzip_proxied",
    "gzip_static",
    "gzip_types",
    "gzip_vary",
    "if",
    "if_modified_since",
    "index",
    "internal",
    "limit_except",
    "limit_rate",
    "limit_rate_after",
    "listen",
    "location",
    "log_not_found",
    "merge_slashes",
    "override_charset",
    "port_in_redirect",
    "recursive_error_pages",
    "return",
    "rewrite",
    "root",
    "server_name",
    "server_name_in_redirect",
    "source_charset",
    "sub_filter",
    "sub_filter_last_modified",
    "sub_filter_once",
    "try_files",
    "types",
})
# Inside a types { } block each entry is "mime/type ext ...;".
MIME_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+-]*/[A-Za-z0-9][A-Za-z0-9.+-]*$")

# The old deny list. Configs saved before the allow list are still checked
# against it when they are written out, so a site that has been running with
# an unusual (but never dangerous) directive isn't taken offline by an
# update; the allow list applies to every save in the config editor.
BLOCKED_DIRECTIVES = {
    "access_log",
    "alias",
    "auth_basic_user_file",
    "client_body_in_file_only",
    "client_body_temp_path",
    "create_full_put_path",
    "daemon",
    "dav_methods",
    "env",
    "error_log",
    "include",
    "load_module",
    "master_process",
    "pid",
    "proxy_store",
    "proxy_store_access",
    "ssi",
    "ssi_types",
    "stub_status",
    "sub_filter_types",
    "user",
    "worker_processes",
    "xslt_stylesheet",
    "image_filter",
    "open_log_file_cache",
}

# Variables that are safe to reference in user-edited configs. Anything not on
# this list (for example $http_*, $arg_*, $cookie_*, $request_uri) carries raw,
# un-normalised client input and could be used to build file paths such as
# "../../etc/passwd" inside try_files, rewrite, index, or error_page.
SAFE_VARIABLES = {
    "uri",
    "document_uri",
    "scheme",
    "host",
    "server_name",
    "server_port",
    "request_method",
    "status",
    "content_type",
    "https",
}
VARIABLE_RE = re.compile(r"\$(\{)?([A-Za-z_][A-Za-z0-9_]*|[0-9])(?(1)\})")
CONTROL_CHARACTERS_RE = re.compile(r"[\x00-\x1f\x7f]")


def safe_comment_text(value: str) -> str:
    """Collapse a user-supplied label so it can live on one nginx comment line."""
    return CONTROL_CHARACTERS_RE.sub(" ", str(value)).strip()[:120]


def status_page(code: str, title: str, message: str, link: bool = True) -> str:
    """A small self-contained HTML page for visitors of hosted sites.

    Used inside nginx ``return`` strings, so it must never contain single
    quotes or ``$`` (nginx variables).
    """
    page = (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<meta name="robots" content="noindex"><title>{title}</title>'
        "<style>"
        ":root{color-scheme:light dark;--bg:#f6f7f9;--fg:#151923;--muted:#525b6c;--card:#fff;--line:#e2e6ec;--accent:#2f64e8}"
        "@media (prefers-color-scheme:dark){:root{--bg:#0b0d12;--fg:#e7eaf0;--muted:#9aa3b5;--card:#141821;--line:#252c39;--accent:#7aa2ff}}"
        "*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;"
        "background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}"
        "main{width:min(440px,100%);text-align:center;padding:40px 32px;background:var(--card);"
        "border:1px solid var(--line);border-radius:16px}"
        ".code{font-size:64px;font-weight:800;letter-spacing:-3px;line-height:1;color:var(--accent);margin:0 0 12px}"
        "h1{font-size:22px;margin:0 0 8px}p{margin:0 0 24px;color:var(--muted)}p:last-child{margin:0}"
        "a{display:inline-block;padding:10px 18px;border-radius:8px;background:var(--accent);color:#fff;"
        "text-decoration:none;font-weight:600}a:hover{filter:brightness(1.1)}"
        f'</style><main><p class="code">{code}</p><h1>{title}</h1><p>{message}</p>'
        + ('<a href="/">Go to the home page</a>' if link else "")
        + "</main></html>"
    )
    assert "'" not in page and "$" not in page
    return page


# Missing page on a hosted site (when the repository has no 404.html).
HOSTED_404_PAGE = status_page(
    "404", "Page not found", "The page you are looking for does not exist or has moved."
)
# Hostname that no running site answers for (typo, stopped or deleted site).
NO_SITE_PAGE = status_page(
    "404",
    "No site here",
    "There is no website at this address right now. It may have been stopped, "
    "renamed, or not deployed yet.",
    link=False,
)
# A site that exists but is stopped (or failed to start).
SITE_PAUSED_PAGE = status_page(
    "503",
    "Site temporarily unavailable",
    "This website is paused right now. Please check back a little later.",
    link=False,
)
# The site gateway itself is down (shown by the outer system Nginx).
OFFLINE_PAGE = status_page(
    "503",
    "Temporarily unavailable",
    "This website is offline for a moment. Please try again shortly.",
    link=False,
)


class NginxConfigError(ValueError):
    pass


@functools.lru_cache(maxsize=1)
def ipv6_loopback_available() -> bool:
    """Whether this host can listen on [::1]. Nginx refuses to start at all if a
    config has an IPv6 listener the host can't open (IPv6 switched off, some
    containers), so such listeners are dropped when the files are written."""
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::1", 0))
    except OSError:
        return False
    return True


_IPV6_LISTEN_RE = re.compile(r"(?m)^[ \t]*listen[ \t]+\[[^\]\n]*\][^;\n]*;[ \t]*\r?\n?")


def drop_ipv6_listeners(config: str) -> str:
    """Remove `listen [...]` lines. The stored configs keep both address
    families so they stay valid when copied to a server that has IPv6."""
    return _IPV6_LISTEN_RE.sub("", config)


def nginx_path(path: str | Path) -> str:
    return Path(path).resolve().as_posix().replace('"', '\\"')


def _server_names(hostnames: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if not hostnames:
        return []
    if isinstance(hostnames, str):
        return [hostnames]
    return list(dict.fromkeys(hostnames))


def build_site_config(
    site_name: str,
    document_root: Path,
    index_file: str,
    port: int,
    spa_fallback: bool,
    hostname: str | list[str] | tuple[str, ...] | None = None,
    gateway_port: int | None = None,
) -> str:
    fallback = f"/{index_file}" if spa_fallback else "=404"
    # A site's own 404.html wins; otherwise serve the built-in page. SPA sites
    # rarely 404 (unknown paths load the index) but hidden files still do.
    if True:
        not_found_location = f"""
    error_page 404 /404.html;
    location = /404.html {{
        internal;
        try_files /404.html @webmanager_not_found;
    }}

    location @webmanager_not_found {{
        default_type text/html;
        return 404 '{HOSTED_404_PAGE}';
    }}
"""
    hostnames = _server_names(hostname)
    if hostnames and gateway_port:
        listeners = (
            f"    listen 127.0.0.1:{port};\n"
            f"    listen [::1]:{port};\n"
            f"    listen 127.0.0.1:{gateway_port};\n"
            f"    listen [::1]:{gateway_port};"
        )
        server_name = " ".join(hostnames)
    else:
        listeners = f"    listen {port};\n    listen [::]:{port};"
        server_name = "_"
    return f"""# Managed by WebManager for {safe_comment_text(site_name)}
server {{
{listeners}
    server_name {server_name};

    root "{nginx_path(document_root)}";
    index {index_file};
    disable_symlinks on;

    location / {{
        try_files $uri $uri/ {fallback};
    }}

    location ~ /\\. {{
        return 404;
    }}
{not_found_location}

    add_header X-Content-Type-Options "nosniff" always;
    add_header Referrer-Policy "strict-origin-when-cross-origin" always;
}}
"""


def build_paused_site_config(hostnames, gateway_port: int) -> str:
    """Placeholder served for a stopped site's addresses.

    Hostnames come from validated domain names and slugs, never free text.
    """
    names = _server_names(hostnames)
    if not names or not gateway_port:
        return ""
    for name in names:
        if not re.fullmatch(r"[a-z0-9.-]+", name):
            raise NginxConfigError(f"Invalid hostname {name!r}.")
    return f"""# Managed by WebManager: stopped site placeholder
server {{
    listen 127.0.0.1:{gateway_port};
    listen [::1]:{gateway_port};
    server_name {" ".join(names)};

    location / {{
        default_type text/html;
        add_header Cache-Control "no-store" always;
        add_header X-Robots-Tag "noindex" always;
        return 503 '{SITE_PAUSED_PAGE}';
    }}
}}
"""


def build_app_config(site_name: str, port: int, hostnames, gateway_port: int) -> str:
    """Reverse-proxy config for a container app. Generated, never user-edited."""
    names = _server_names(hostnames)
    if not names or not gateway_port:
        raise NginxConfigError("Apps need a public domain.")
    for name in names:
        if not re.fullmatch(r"[a-z0-9.-]+", name):
            raise NginxConfigError(f"Invalid hostname {name!r}.")
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise NginxConfigError("Invalid app port.")
    return f"""# Managed by WebManager for {safe_comment_text(site_name)} (app)
server {{
    listen 127.0.0.1:{gateway_port};
    listen [::1]:{gateway_port};
    server_name {" ".join(names)};

    client_max_body_size 25m;

    location / {{
        proxy_pass http://127.0.0.1:{port};
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header X-Forwarded-For $http_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $http_x_forwarded_proto;
        proxy_set_header X-Real-IP $http_x_real_ip;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $webmanager_connection_upgrade;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }}

    error_page 502 503 504 = @webmanager_app_down;
    location @webmanager_app_down {{
        default_type text/html;
        add_header Cache-Control "no-store" always;
        return 503 '{SITE_PAUSED_PAGE}';
    }}
}}
"""


_NOT_FOUND_BLOCK = f"""
    error_page 404 /404.html;
    location = /404.html {{
        internal;
        try_files /404.html @webmanager_not_found;
    }}

    location @webmanager_not_found {{
        default_type text/html;
        return 404 '{HOSTED_404_PAGE}';
    }}
"""
_LEGACY_NOT_FOUND = re.compile(
    r"\n    location @webmanager_not_found \{\n        default_type text/html;\n"
    r"        return 404 '[^']*';\n    \}\n"
)
_LEGACY_DOTFILES = "    location ~ /\\. {\n        deny all;\n    }\n"


def upgrade_legacy_site_config(config: str) -> str:
    """Give configs generated by older WebManager versions the new 404 pages.

    Only the exact blocks WebManager used to generate are replaced, so hand
    edits elsewhere are kept. Returns the config unchanged when it doesn't
    look like an older generated config.
    """
    if (
        "error_page" in config
        or not config.startswith("# Managed by WebManager for")
        or _LEGACY_DOTFILES not in config
    ):
        return config
    upgraded = config.replace(
        _LEGACY_DOTFILES,
        "    location ~ /\\. {\n        return 404;\n    }\n",
        1,
    )
    upgraded = _LEGACY_NOT_FOUND.sub("\n", upgraded, count=1)
    upgraded = upgraded.replace("@webmanager_not_found;", "=404;", 1)
    marker = "\n    add_header X-Content-Type-Options"
    if marker not in upgraded:
        return config
    upgraded = upgraded.replace(marker, _NOT_FOUND_BLOCK + marker, 1)
    return re.sub(r"\n{3,}", "\n\n", upgraded)


_REPLICA_HOST_RE = re.compile(r"^replica\d{1,4}(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
_REPLICA_UPSTREAM_RE = re.compile(r"^https?://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?$")
REPLICA_DOWN_PAGE = (
    "<!doctype html><meta charset=utf-8><title>Replica not answering</title>"
    "<body style=\"font-family:system-ui,sans-serif;max-width:34rem;margin:15vh auto;padding:0 1rem\">"
    "<h1>This replica isn\\'t answering</h1><p>The primary passed the request on, but the replica "
    "didn\\'t answer. Check that it is on and WebManager is running there (sudo webmanager-doctor), "
    "or open it from the Servers list on the primary\\'s System page.</p></body>"
)


def build_main_config(
    prefix: Path,
    config_directory: Path,
    gateway_port: int | None = None,
    dashboard_hostnames: tuple[str, ...] = (),
    app_port: int | None = None,
    replica_routes: tuple[tuple[str, str], ...] = (),
) -> str:
    prefix_path = nginx_path(prefix)
    config_path = nginx_path(config_directory / "*.conf")
    gateway_default = ""
    if gateway_port:
        dashboard_proxy = ""
        for hostname, upstream in replica_routes:
            # replicaN.<dashboard domain> on the primary: passed through to
            # that replica's dashboard over the local network.
            if not _REPLICA_HOST_RE.fullmatch(hostname) or not _REPLICA_UPSTREAM_RE.fullmatch(upstream):
                continue
            dashboard_proxy += f"""
    server {{
        listen 127.0.0.1:{gateway_port};
        listen [::1]:{gateway_port};
        server_name {hostname};
        client_max_body_size 2m;

        location / {{
            proxy_pass {upstream};
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-Host $host;
            proxy_set_header X-Forwarded-For $http_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $http_x_forwarded_proto;
            proxy_ssl_server_name on;
            proxy_connect_timeout 5s;
            proxy_read_timeout 60s;
            proxy_intercept_errors off;
            error_page 502 504 = @webmanager_replica_down;
        }}

        location @webmanager_replica_down {{
            default_type text/html;
            return 502 '{REPLICA_DOWN_PAGE}';
        }}
    }}
"""
        if dashboard_hostnames and app_port:
            server_names = " ".join(dashboard_hostnames)
            dashboard_proxy += f"""
    server {{
        listen 127.0.0.1:{gateway_port};
        listen [::1]:{gateway_port};
        server_name {server_names};

        location / {{
            proxy_pass http://127.0.0.1:{app_port};
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-Host $host;
            proxy_set_header X-Real-IP $http_x_forwarded_for;
            proxy_set_header X-Forwarded-For $http_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $http_x_forwarded_proto;
        }}
    }}
"""
        gateway_default = f"""
    server {{
        listen 127.0.0.1:{gateway_port} default_server;
        listen [::1]:{gateway_port} default_server;
        server_name _;
        default_type text/html;
        return 404 '{NO_SITE_PAGE}';
    }}
{dashboard_proxy}
"""
    return f"""worker_processes auto;
pid "{prefix_path}/nginx.pid";
error_log "{prefix_path}/error.log";

events {{
    worker_connections 1024;
}}

http {{
    log_format webmanager escape=json
        '{{"time":"$time_iso8601","host":"$host","status":$status,'
        '"bytes":$body_bytes_sent,"request_time":$request_time,'
        '"client":"$http_x_forwarded_for","method":"$request_method",'
        '"uri":"$request_uri","referer":"$http_referer",'
        '"agent":"$http_user_agent"}}';
    default_type application/octet-stream;
    types {{
        text/html html htm;
        text/css css;
        text/plain txt;
        application/javascript js mjs;
        application/json json;
        application/wasm wasm;
        image/svg+xml svg;
        image/png png;
        image/jpeg jpg jpeg;
        image/gif gif;
        image/webp webp;
        image/x-icon ico;
        font/woff woff;
        font/woff2 woff2;
    }}
    access_log "{prefix_path}/access.log" webmanager;
    map $http_upgrade $webmanager_connection_upgrade {{
        default upgrade;
        "" "";
    }}
    client_body_temp_path "{prefix_path}/temp/client_body";
    proxy_temp_path "{prefix_path}/temp/proxy";
    fastcgi_temp_path "{prefix_path}/temp/fastcgi";
    uwsgi_temp_path "{prefix_path}/temp/uwsgi";
    scgi_temp_path "{prefix_path}/temp/scgi";
    sendfile on;
    keepalive_timeout 65;
    server_tokens off;
{gateway_default}
    include "{config_path}";
}}
"""


def config_uses_port(config: str, port: int) -> bool:
    return bool(re.search(rf"(?m)^\s*listen\s+(?:\[[^\]]+\]:)?{port}\b", config))


def route_site_config(
    config: str,
    port: int,
    hostname: str | list[str] | tuple[str, ...],
    gateway_port: int,
) -> str:
    server_names = " ".join(_server_names(hostname))
    routed = re.sub(
        r"(?m)^[ \t]*listen[ \t]+[^;\r\n]+;[ \t]*(?:\r?\n)?",
        "",
        config,
    )
    listeners = (
        f"    listen 127.0.0.1:{port};\n"
        f"    listen [::1]:{port};\n"
        f"    listen 127.0.0.1:{gateway_port};\n"
        f"    listen [::1]:{gateway_port};\n"
    )
    routed, count = re.subn(
        r"(?m)^\s*server_name\s+[^;]+;",
        f"    server_name {server_names};",
        routed,
        count=1,
    )
    if count == 0:
        routed = re.sub(
            r"(?m)^(\s*server\s*\{\s*)$",
            rf"\1\n    server_name {server_names};",
            routed,
            count=1,
        )
    return re.sub(
        r"(?m)^(\s*server\s*\{\s*)$",
        rf"\1\n{listeners.rstrip()}",
        routed,
        count=1,
    )


def validate_site_config(
    config: str,
    document_root: str | Path,
    port: int,
    hostname: str | list[str] | tuple[str, ...] | None = None,
    gateway_port: int | None = None,
    strict: bool = True,
):
    """Refuse a site config that could reach outside its own site.

    ``strict`` (the default, used for every save) allows only
    ALLOWED_DIRECTIVES. ``strict=False`` is the older deny-list check, used
    only when already stored configs are written out again.
    """
    directives = _parse_directives(_tokenize(config))
    if len(directives) != 1 or directives[0][0].lower() != "server" or directives[0][2] is None:
        raise NginxConfigError("Configuration must contain exactly one server block.")

    expected_root = Path(document_root).resolve()
    server_directives = directives[0][2]
    server_roots = [
        arguments
        for name, arguments, nested in server_directives
        if name.lower() == "root" and nested is None
    ]
    if not server_roots or any(
        len(arguments) != 1 or Path(arguments[0]).resolve() != expected_root
        for arguments in server_roots
    ):
        raise NginxConfigError("The server block must keep the assigned document root.")

    server_symlink_guards = [
        arguments
        for name, arguments, nested in server_directives
        if name.lower() == "disable_symlinks" and nested is None
    ]
    if not server_symlink_guards or any(
        not arguments or arguments[0].lower() != "on"
        for arguments in server_symlink_guards
    ):
        raise NginxConfigError("The server block must keep disable_symlinks on.")

    seen_ports = set()
    allowed_ports = {port}
    hostnames = _server_names(hostname)
    if hostnames and gateway_port:
        allowed_ports.add(gateway_port)
        server_names = [
            arguments
            for name, arguments, nested in server_directives
            if name.lower() == "server_name" and nested is None
        ]
        if server_names != [hostnames]:
            raise NginxConfigError(
                f"The server block must keep hostnames {' '.join(hostnames)}."
            )

    def inspect(children, inside_server=True, in_types=False):
        for name, arguments, nested in children:
            directive = name.lower()
            if directive == "server" and inside_server:
                raise NginxConfigError("Nested or additional server blocks are not allowed.")
            for token in (name, *arguments):
                _check_token(token)
            if in_types:
                if (
                    nested is not None
                    or not MIME_TYPE_RE.match(name)
                    or not arguments
                    or not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", value) for value in arguments)
                ):
                    raise NginxConfigError(
                        "A types block may only list MIME types and file extensions."
                    )
                continue
            if strict and directive not in ALLOWED_DIRECTIVES:
                raise NginxConfigError(
                    f"The {name} directive is not allowed in managed configs. Allowed: "
                    f"{', '.join(sorted(ALLOWED_DIRECTIVES))}."
                )
            if directive == "types" and nested is None:
                raise NginxConfigError("types needs a { } block.")
            if (
                directive in BLOCKED_DIRECTIVES
                or directive.endswith("_pass")
                or directive.startswith(("perl", "js_"))
                or "lua" in directive
                or directive.startswith("ssl_")
            ):
                raise NginxConfigError(f"The {name} directive is not allowed in managed configs.")

            if directive == "listen":
                if len(arguments) != 1:
                    # Extra parameters (default_server, ssl, proxy_protocol, ...)
                    # could take over the gateway or break every other site.
                    raise NginxConfigError(
                        "Each listen directive may only give an address and port."
                    )
                listen_port = _listen_port(arguments[0])
                if listen_port not in allowed_ports:
                    expected = " or ".join(str(value) for value in sorted(allowed_ports))
                    raise NginxConfigError(
                        f"Every listen directive must use managed port {expected}."
                    )
                seen_ports.add(listen_port)
            elif directive == "root":
                if len(arguments) != 1 or Path(arguments[0]).resolve() != expected_root:
                    raise NginxConfigError("The root directive must keep the assigned document root.")
            elif directive == "disable_symlinks":
                if not arguments or arguments[0].lower() != "on":
                    raise NginxConfigError("disable_symlinks must remain enabled.")

            if nested is not None:
                inspect(nested, in_types=strict and directive == "types")

    inspect(directives[0][2])
    if port not in seen_ports:
        raise NginxConfigError(f"Configuration must listen on assigned port {port}.")
    if gateway_port and gateway_port not in seen_ports:
        raise NginxConfigError(
            f"Configuration must listen on gateway port {gateway_port}."
        )


def _check_token(token: str):
    if CONTROL_CHARACTERS_RE.search(token.replace("\t", " ")):
        raise NginxConfigError("Configuration values cannot contain control characters.")
    if re.search(r"(^|[/\\])\.\.($|[/\\])", token):
        raise NginxConfigError("Parent-directory paths (..) are not allowed in managed configs.")
    for match in VARIABLE_RE.finditer(token):
        variable = match.group(2)
        if variable.isdigit():
            continue
        if variable.lower() not in SAFE_VARIABLES:
            raise NginxConfigError(
                f"The ${variable} variable is not allowed in managed configs. "
                f"Allowed variables: {', '.join('$' + name for name in sorted(SAFE_VARIABLES))}, and regex captures."
            )


def _listen_port(endpoint: str) -> int | None:
    if endpoint.isdigit():
        return int(endpoint)
    match = re.search(r":(\d+)$", endpoint)
    return int(match.group(1)) if match else None


_NGINX_SPACE = " \t\r\n"


def _tokenize(config: str) -> list[str]:
    """Split a config into words the way Nginx itself does. Anything Nginx
    could read differently from this function is refused, because a word
    this check doesn't see is a directive nobody checked: a "#" in the middle
    of a word (Nginx: part of the word, not a comment), a "}" in a word,
    "${", text right after a closing quote, a quoted "{", "}" or ";", and
    characters that only one of the two treats as a space."""
    for character in config:
        if (character < " " and character not in "\t\r\n") or character > "~":
            raise NginxConfigError(
                "Configuration may only contain plain (ASCII) letters, digits and punctuation."
            )
    tokens = []
    index = 0
    while index < len(config):
        character = config[index]
        if character in _NGINX_SPACE:
            index += 1
            continue
        if character == "#":
            newline = config.find("\n", index)
            index = len(config) if newline == -1 else newline + 1
            continue
        if character in "{};":
            tokens.append(character)
            index += 1
            continue
        if character in {'"', "'"}:
            quote = character
            index += 1
            value = []
            while index < len(config) and config[index] != quote:
                if config[index] == "\\" and index + 1 < len(config):
                    index += 1
                value.append(config[index])
                index += 1
            if index >= len(config):
                raise NginxConfigError("Configuration contains an unterminated quoted value.")
            if "".join(value) in ("{", "}", ";"):
                # It would be taken for the punctuation itself further on.
                raise NginxConfigError("A quoted value can't be just '{', '}' or ';'.")
            tokens.append("".join(value))
            index += 1
            if index < len(config) and config[index] not in _NGINX_SPACE + ";{":
                raise NginxConfigError("Put a space or ';' after a closing quote.")
            continue

        value = []
        while index < len(config) and config[index] not in _NGINX_SPACE and config[index] not in "{};":
            if config[index] == "#":
                raise NginxConfigError(
                    "A '#' may only start a comment: put a space before it, or quote the value."
                )
            if config[index] == "$" and config[index + 1 : index + 2] == "{":
                raise NginxConfigError("'${' is not allowed in managed configs; write $name instead.")
            if config[index] == "\\" and index + 1 < len(config):
                index += 1
            value.append(config[index])
            index += 1
        if index < len(config) and config[index] == "}" and value:
            raise NginxConfigError("Put a ';' or a space before a closing brace.")
        if value:
            tokens.append("".join(value))
    return tokens


def _parse_directives(tokens: list[str], start: int = 0, nested: bool = False):
    directives = []
    header = []
    index = start
    while index < len(tokens):
        token = tokens[index]
        if token == "}":
            if header:
                raise NginxConfigError(f"Missing ';' after '{' '.join(header)[:80]}'.")
            if not nested:
                raise NginxConfigError("Configuration contains an unexpected closing brace.")
            return directives, index + 1
        if token == ";":
            if not header:
                raise NginxConfigError("Configuration contains an empty directive.")
            directives.append((header[0], header[1:], None))
            header = []
            index += 1
            continue
        if token == "{":
            if not header:
                raise NginxConfigError("Configuration contains an unnamed block.")
            children, index = _parse_directives(tokens, index + 1, nested=True)
            directives.append((header[0], header[1:], children))
            header = []
            continue
        header.append(token)
        index += 1

    if nested:
        raise NginxConfigError("Configuration contains an unclosed block.")
    if header:
        raise NginxConfigError("The final directive is missing a semicolon.")
    return directives
