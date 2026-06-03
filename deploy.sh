#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOCAL_PYTEST="$ROOT_DIR/.venv/bin/pytest"
LOCAL_RUFF="$ROOT_DIR/.venv/bin/ruff"

SERVER_HOST="${SERVER_HOST:?Set SERVER_HOST, for example deploy@example-host}"
SERVER_GIT_URL="${SERVER_GIT_URL:?Set SERVER_GIT_URL to the remote server repository URL}"
REMOTE_APP_DIR="${REMOTE_APP_DIR:?Set REMOTE_APP_DIR to the application directory on the server}"

if [[ ! -x "$LOCAL_PYTEST" || ! -x "$LOCAL_RUFF" ]]; then
  echo "Local virtualenv is missing. Run: python -m venv .venv && .venv/bin/pip install -e '.[dev]'" >&2
  exit 1
fi

"$LOCAL_PYTEST" -q
"$LOCAL_RUFF" check "$ROOT_DIR/src" "$ROOT_DIR/tests"

cd "$ROOT_DIR"
git fetch "$SERVER_GIT_URL"
SERVER_HEAD="$(git rev-parse FETCH_HEAD)"
LOCAL_HEAD="$(git rev-parse HEAD)"

if ! git merge-base --is-ancestor "$SERVER_HEAD" "$LOCAL_HEAD"; then
  echo "Server has commits not contained in local HEAD - deploy blocked" >&2
  exit 1
fi

if ssh "$SERVER_HOST" "cd '$REMOTE_APP_DIR' && ! git diff --quiet"; then
  echo "Server worktree is dirty - deploy blocked" >&2
  exit 1
fi

echo "Public template deploy safety checks passed. Add your own backup, sync, restart, and health-check steps."
