#!/bin/zsh
# One finite maintenance command. The Python entry enforces actual session time.
set -euo pipefail
REPO_DIR="${0:A:h:h}"
export TZ=Asia/Shanghai
export PYTHONUNBUFFERED=1
LOG_DIR="${REPO_DIR}/.cache/chanlun/close-maintenance/logs"
mkdir -p "$LOG_DIR"
cd "$REPO_DIR"
exec /usr/bin/python3 "$REPO_DIR/scripts/close_maintenance_run.py" "$@" \
    >>"$LOG_DIR/run.log" 2>&1
