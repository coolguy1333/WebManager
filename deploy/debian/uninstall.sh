#!/usr/bin/env bash
set -Eeuo pipefail

APP_DIR=/opt/webmanager
DATA_DIR=/var/lib/webmanager
CONFIG_DIR=/etc/webmanager
SERVICE_FILE=/etc/systemd/system/webmanager.service
NGINX_AVAILABLE=/etc/nginx/sites-available/webmanager
NGINX_ENABLED=/etc/nginx/sites-enabled/webmanager
SITE_NGINX_AVAILABLE=/etc/nginx/sites-available/webmanager-sites
SITE_NGINX_ENABLED=/etc/nginx/sites-enabled/webmanager-sites
UPDATER_SCRIPT=/usr/local/sbin/webmanager-update
UPDATER_SERVICE=/etc/systemd/system/webmanager-update.service
UPDATER_TIMER=/etc/systemd/system/webmanager-update.timer
UPDATER_PATH=/etc/systemd/system/webmanager-update.path
UNINSTALL_COMMAND=/usr/local/sbin/webmanager-uninstall
DOCTOR_COMMAND=/usr/local/sbin/webmanager-doctor
SOURCE_ADDRESS_COMMAND=/usr/local/sbin/webmanager-source-address
RESTORE_COMMAND=/usr/local/sbin/webmanager-restore
PROMOTE_COMMAND=/usr/local/sbin/webmanager-promote
ENABLE_APPS_COMMAND=/usr/local/sbin/webmanager-enable-apps
CONTROL_COMMAND=/usr/local/sbin/webmanager-control
CONTROL_SERVICE=/etc/systemd/system/webmanager-control.service
CONTROL_PATH=/etc/systemd/system/webmanager-control.path
LOGROTATE_FILE=/etc/logrotate.d/webmanager
UPDATER_STATE=/var/lib/webmanager-updater
PURGE_DATA=0

if [[ ${1:-} == "--purge" ]]; then
    PURGE_DATA=1
elif [[ $# -gt 0 ]]; then
    echo "Usage: sudo $0 [--purge]" >&2
    exit 1
fi

if [[ $EUID -ne 0 ]]; then
    echo "Run this uninstaller as root." >&2
    exit 1
fi

systemctl disable --now webmanager 2>/dev/null || true
systemctl stop webmanager-update.service 2>/dev/null || true
systemctl disable --now webmanager-update.timer 2>/dev/null || true
systemctl disable --now webmanager-update.path 2>/dev/null || true
systemctl disable --now webmanager-control.path 2>/dev/null || true

if [[ -r "$DATA_DIR/nginx/nginx.pid" ]]; then
    MANAGED_NGINX_PID=$(tr -d '[:space:]' <"$DATA_DIR/nginx/nginx.pid")
    # The file belongs to the service user, so only believe it when the
    # process really is that user's Nginx; root must not stop anything else.
    if [[ $MANAGED_NGINX_PID =~ ^[0-9]+$ ]] && [[ $MANAGED_NGINX_PID -gt 1 ]] \
        && [[ $(stat -c %U "/proc/$MANAGED_NGINX_PID" 2>/dev/null) == webmanager ]] \
        && [[ $(readlink "/proc/$MANAGED_NGINX_PID/exe" 2>/dev/null) == */nginx* ]]; then
        kill "$MANAGED_NGINX_PID" 2>/dev/null || true
    fi
fi

systemctl disable --now webmanager-app-firewall.service 2>/dev/null || true
rm -f /etc/systemd/system/webmanager-app-firewall.service
rm -rf /etc/systemd/system/webmanager.service.d
if [[ $PURGE_DATA -eq 1 ]] && command -v docker >/dev/null 2>&1; then
    # App containers, images and data volumes created by WebManager.
    docker ps -aq --filter label=webmanager.app | xargs -r docker rm -f >/dev/null 2>&1 || true
    docker images -q --filter label=webmanager.app | xargs -r docker rmi -f >/dev/null 2>&1 || true
    docker volume ls -q --filter name=webmanager-app- | xargs -r docker volume rm >/dev/null 2>&1 || true
fi

rm -f "$SERVICE_FILE" "$UPDATER_SERVICE" "$UPDATER_TIMER" "$UPDATER_PATH" "$UPDATER_SCRIPT" "$UNINSTALL_COMMAND" "$DOCTOR_COMMAND" "$SOURCE_ADDRESS_COMMAND" "$RESTORE_COMMAND" "$PROMOTE_COMMAND" "$LOGROTATE_FILE" \
    "$ENABLE_APPS_COMMAND" "$CONTROL_COMMAND" "$CONTROL_SERVICE" "$CONTROL_PATH"
systemctl daemon-reload
systemctl reset-failed webmanager webmanager-update.service 2>/dev/null || true

rm -f "$NGINX_ENABLED" "$NGINX_AVAILABLE" "$SITE_NGINX_ENABLED" "$SITE_NGINX_AVAILABLE"
if command -v nginx >/dev/null 2>&1 && nginx -t; then
    systemctl reload nginx 2>/dev/null || true
fi

rm -rf "$APP_DIR"

if [[ $PURGE_DATA -eq 1 ]]; then
    rm -rf "$DATA_DIR"
    rm -rf "$CONFIG_DIR"
    rm -rf "$UPDATER_STATE"
    deluser webmanager 2>/dev/null || true
    delgroup webmanager 2>/dev/null || true
    echo "WebManager and all stored data were removed."
else
    echo "WebManager was removed. Stored data remains in $DATA_DIR."
    echo "Configuration remains in $CONFIG_DIR for a later reinstall."
    echo "Updater rollback files remain in $UPDATER_STATE."
    echo "Run with --purge to remove data and the service account too."
fi
