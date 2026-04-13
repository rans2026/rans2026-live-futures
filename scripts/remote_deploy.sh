#!/usr/bin/env bash

set -euo pipefail

APP_DIR="${1:-/opt/rans2025-live}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
SERVICE_NAME="${SERVICE_NAME:-rans-live}"

if [[ ! -f "${APP_DIR}/pyproject.toml" ]]; then
  echo "pyproject.toml not found in ${APP_DIR}" >&2
  exit 1
fi

cd "${APP_DIR}"

if ! id rans >/dev/null 2>&1; then
  useradd --system --home /var/lib/rans --create-home --shell /usr/sbin/nologin rans
fi

mkdir -p /var/lib/rans2025-live/runtime/live
chown -R rans:rans /var/lib/rans2025-live || true

if [[ ! -d .venv ]]; then
  "${PYTHON_BIN}" -m venv .venv
fi

.venv/bin/pip install --upgrade pip setuptools wheel
.venv/bin/pip install -e .

if systemctl list-unit-files | grep -q "^${SERVICE_NAME}\\.service"; then
  systemctl daemon-reload
  systemctl restart "${SERVICE_NAME}"
  systemctl status "${SERVICE_NAME}" --no-pager --lines=20 || true
else
  echo "Service ${SERVICE_NAME}.service is not installed yet."
  echo "Install the service unit, then rerun this script."
fi
