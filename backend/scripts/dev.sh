#!/usr/bin/env bash
set -euo pipefail

# resolve paths from the script itself so this works from any directory
BACKEND_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO_DIR="$(dirname "$BACKEND_DIR")"

if [ ! -f "$REPO_DIR/.env" ]; then
    echo "no .env at $REPO_DIR/.env, copy .env.example and fill it in" >&2
    exit 1
fi

# uvicorn reads config from the environment, so .env must be exported before it starts
set -a
. "$REPO_DIR/.env"
set +a

# an explicit first argument wins, otherwise fall back to .env and then the default
PORT="${1:-${BACKEND_PORT:-8000}}"

if [ -z "${GOOGLE_OAUTH_CLIENT_ID:-}" ]; then
    echo "warning: GOOGLE_OAUTH_CLIENT_ID is empty, google sign-in will fail" >&2
fi

echo "backend on 0.0.0.0:$PORT, callback ${GOOGLE_OAUTH_REDIRECT_URI:-unset}"
cd "$BACKEND_DIR"
exec .venv/bin/uvicorn app.main:app --reload --host 0.0.0.0 --port "$PORT"
