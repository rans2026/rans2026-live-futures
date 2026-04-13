#!/usr/bin/env bash
set -euo pipefail

# Removes runtime artifacts while preserving core state:
# - runtime/backtest_history.db
# - runtime/backtest_market_data_cache/
# - runtime/backups/
#
# Usage:
#   scripts/cleanup_runtime.sh          # delete artifacts
#   scripts/cleanup_runtime.sh --dry-run

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_DIR="${ROOT_DIR}/runtime"
DRY_RUN=0

if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=1
fi

if [[ ! -d "${RUNTIME_DIR}" ]]; then
  echo "No runtime directory found at: ${RUNTIME_DIR}"
  exit 0
fi

should_keep() {
  local name="$1"
  case "${name}" in
    backtest_history.db|backtest_market_data_cache|backups)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

echo "Runtime cleanup target: ${RUNTIME_DIR}"
echo "Keeping: backtest_history.db, backtest_market_data_cache/, backups/"
[[ ${DRY_RUN} -eq 1 ]] && echo "Mode: DRY RUN (no files will be deleted)"

shopt -s dotglob nullglob
for path in "${RUNTIME_DIR}"/*; do
  name="$(basename "${path}")"
  if should_keep "${name}"; then
    continue
  fi
  if [[ ${DRY_RUN} -eq 1 ]]; then
    echo "[dry-run] remove ${path}"
  else
    rm -rf "${path}"
    echo "removed ${path}"
  fi
done

echo "Cleanup complete."
