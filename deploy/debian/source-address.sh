#!/usr/bin/env bash
# sudo webmanager-source-address                          list the sources
# sudo webmanager-source-address ID NEW_ADDRESS [--branch BRANCH | --default-branch]
#
# Point a source at its repository's new address after the repository moved
# (to another account or organisation) or was renamed. Its sites, domains,
# settings and history stay. The new address is tested first, with the
# owner's access; if this server can't read it, nothing changes. Run it on the
# primary; it works even when the dashboard can't be reached.
set -Eeuo pipefail

if [[ $EUID -ne 0 ]]; then
    exec sudo "$0" "$@"
fi

# --- load_env_file: begin (the same as in doctor.sh; tests/test_settings_editor.py checks) ---
# Export the settings the way systemd's EnvironmentFile= hands them to the
# service, without ever running the file as shell code: `source` would
# execute anything in it (a value like a@b.co&reboot) as root. Blank lines and
# comments are skipped, keys must look like NAME_1, and one pair of matching
# outer quotes is removed. Nothing in a value is expanded.
load_env_file() {
    local line key value
    while IFS= read -r line || [[ -n $line ]]; do
        line=${line%$'\r'}
        # Leading and trailing whitespace, as systemd ignores it.
        line="${line#"${line%%[![:space:]]*}"}"
        line="${line%"${line##*[![:space:]]}"}"
        [[ -z $line || $line == "#"* || $line == ";"* ]] && continue
        [[ $line == *=* ]] || continue
        key=${line%%=*}
        value=${line#*=}
        key="${key%"${key##*[![:space:]]}"}"
        value="${value#"${value%%[![:space:]]*}"}"
        [[ $key =~ ^[A-Z_][A-Z0-9_]*$ ]] || continue
        # Names that change how this (root) script itself runs are never
        # taken from the file: where programs and libraries are found.
        case $key in
            PATH | IFS | HOME | SHELL | ENV | BASH_ENV | CDPATH | GLOBIGNORE | LD_* | PYTHON* | BASH_FUNC*) continue ;;
        esac
        if [[ ${#value} -ge 2 && ( ( $value == \"*\" ) || ( $value == \'*\' ) ) ]]; then
            value=${value:1:${#value}-2}
        fi
        export "$key=$value"
    done <"$1"
}
# --- load_env_file: end ---

load_env_file /etc/webmanager/webmanager.env
export HOME=/var/lib/webmanager

cd /opt/webmanager
exec runuser -u webmanager --preserve-environment -- \
    /opt/webmanager/.venv/bin/python /opt/webmanager/run.py source-address "$@"
