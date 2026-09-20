#!/usr/bin/env bash
set -euo pipefail

# resolve paths from the script itself so this works from any directory
DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(dirname "$DEPLOY_DIR")"
BACKEND_DIR="$REPO_DIR/backend"
DATA_DIR="$BACKEND_DIR/data"

SERVICE_USER=lxdmon
UNITS=(monitor-api.service monitor-collector.service)
SYSTEMD_DIR=/etc/systemd/system

if [ "$(id -u)" -ne 0 ]; then
    echo "run this with sudo, it installs system units and creates a system user" >&2
    exit 1
fi

if [ ! -f "$REPO_DIR/.env" ]; then
    echo "no .env at $REPO_DIR/.env, copy .env.example and fill it in first" >&2
    exit 1
fi

if [ ! -x "$BACKEND_DIR/.venv/bin/uvicorn" ]; then
    echo "no virtualenv at $BACKEND_DIR/.venv, create it and install requirements.txt first" >&2
    exit 1
fi

# a dedicated account with no shell and no home, so a compromise of the api is not a login on this box
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    echo "creating system user $SERVICE_USER"
    useradd --system --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi

# lxd for the socket, ubuntu to traverse the home directory this deployment lives under
for group in lxd ubuntu; do
    if getent group "$group" >/dev/null; then
        usermod --append --groups "$group" "$SERVICE_USER"
    else
        echo "warning: group $group does not exist, the services may not start" >&2
    fi
done

# sqlite writes the database file and its journal beside it, so both the directory and the file need group write
mkdir -p "$DATA_DIR"

if [ ! -f "$DATA_DIR/app.db" ]; then
    echo "no database yet, running migrations"
    # runs as the service user so the new file is not left root-owned and unwritable by the services
    sudo -u "$SERVICE_USER" env SQLITE_DB_PATH="$DATA_DIR/app.db" "$BACKEND_DIR/.venv/bin/python" \
        "$BACKEND_DIR/scripts/init_db.py"
fi

# the services must own these files, not merely be able to write them. tinyflux rewrites the metrics file through
# shutil.copy on every delete, and copy ends in a chmod that only the owner is allowed to make. a file owned by
# someone else fails that chmod, and tinyflux leaves its handle closed when the copy raises, which silently
# stopped six hours of metrics writes in testing
chown -R "$SERVICE_USER":ubuntu "$DATA_DIR"
chmod 2775 "$DATA_DIR"
find "$DATA_DIR" -maxdepth 1 -type f -exec chmod 664 {} +

for unit in "${UNITS[@]}"; do
    echo "installing $unit"
    install -m 644 "$DEPLOY_DIR/$unit" "$SYSTEMD_DIR/$unit"
done

systemctl daemon-reload
systemctl enable --now monitor-api monitor-collector

echo
systemctl --no-pager --lines=0 status monitor-api monitor-collector || true
echo
echo "installed. both services are enabled, so they come back on their own after a reboot."
