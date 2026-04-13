#!/usr/bin/env bash

set -euo pipefail

if [[ $# -lt 1 || $# -gt 2 ]]; then
  echo "Usage: $0 <user@host> [remote_dir]" >&2
  exit 1
fi

REMOTE_HOST="$1"
REMOTE_DIR="${2:-/opt/rans2025-live}"

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "Syncing ${ROOT_DIR} -> ${REMOTE_HOST}:${REMOTE_DIR}"

rsync -az --delete \
  --exclude ".git/" \
  --exclude ".venv/" \
  --exclude ".pytest_cache/" \
  --exclude ".mypy_cache/" \
  --exclude ".ruff_cache/" \
  --exclude ".vscode/" \
  --exclude "runtime/" \
  --exclude "__pycache__/" \
  --exclude "*.pyc" \
  --exclude ".env" \
  "${ROOT_DIR}/" "${REMOTE_HOST}:${REMOTE_DIR}/"

echo "Sync complete."
echo "Next step:"
echo "  ssh ${REMOTE_HOST} 'sudo ${REMOTE_DIR}/scripts/remote_deploy.sh ${REMOTE_DIR}'"
