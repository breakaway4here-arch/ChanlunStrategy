#!/bin/zsh
# Install only this finite maintenance label. Installation never starts a job.
set -euo pipefail
REPO_DIR="${0:A:h:h}"
RUNTIME_ROOT="/Users/yangfan/yf_source/ChanlunStrategy/.worktrees/production-runtime"
LABEL="com.breakaway4here.chanlun-close-maintenance"
TARGET="${HOME}/Library/LaunchAgents/${LABEL}.plist"
MARKET_DB="${CHANLUN_MARKET_HISTORY_DB_PATH:-${REPO_DIR}/.cache/chanlun/market_history.sqlite}"
QUERY_RUNNER="${CHANLUN_IWENCAI_RUNNER:-${REPO_DIR:h:h}/scripts/run_iwencai_skill.sh}"
[[ "$REPO_DIR" == "$RUNTIME_ROOT" ]] || { print -u2 "installer must run from the production checkout"; exit 1; }
[[ ! -e "$TARGET" && ! -L "$TARGET" ]] || { print -u2 "maintenance LaunchAgent already exists"; exit 1; }
if [[ -n "$(/usr/bin/git -C "$REPO_DIR" status --porcelain --untracked-files=normal -- . ':(exclude).codegraph/**' ':(exclude).idea/**')" ]]; then
    print -u2 "release checkout must be clean"
    exit 1
fi
for required in AGENTS.md scripts/recover_close_gaps.py scripts/close_maintenance_run.py scripts/close_maintenance_run.sh scripts/prepare_close_maintenance_launchd.py "launchd/${LABEL}.plist"; do
    /usr/bin/git -C "$REPO_DIR" ls-files --error-unmatch "$required" >/dev/null
done
/bin/mkdir -p "${HOME}/Library/LaunchAgents" "${REPO_DIR}/.cache/chanlun/close-maintenance/logs"
/usr/bin/python3 "${REPO_DIR}/scripts/prepare_close_maintenance_launchd.py" \
    --root "$REPO_DIR" --db "$MARKET_DB" --iwencai-runner "$QUERY_RUNNER" --output "$TARGET"
if ! /bin/launchctl bootstrap "gui/${UID}" "$TARGET"; then
    /bin/rm -f "$TARGET"
    exit 1
fi
print "Installed finite 14:10 maintenance LaunchAgent without running it"
