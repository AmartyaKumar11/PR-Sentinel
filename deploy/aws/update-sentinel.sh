#!/usr/bin/env bash
# Code-only update of PR Sentinel on the box. Run as root, e.g. over SSM. Restarts pr-sentinel and nothing else.
#   update-sentinel.sh [--force] [<ref>]
#     ref    branch, tag or sha (default: $SENTINEL_REPO_REF, else feat/treefleet-autopilot)
#     --force  restart even when a fix or verify looks active (accepted/in_progress task, recent agent or webhook traffic)
# A first install, or a change to a unit or proxy file, goes through bootstrap-sentinel.sh instead (exit 3 here).
# Exit codes: 0 done, 1 a step failed, 2 bad usage, 3 deploy files changed, 4 busy (use --force).
set -euo pipefail

APP_DIR=/opt/pr-sentinel
DATA_DIR=/var/lib/pr-sentinel
DB="$DATA_DIR/sentinel.db"
FORCE=0
REF="${SENTINEL_REPO_REF:-feat/treefleet-autopilot}"

while [ $# -gt 0 ]; do
  case "$1" in
    --force) FORCE=1 ;;
    -*) echo "unknown option: $1" >&2; exit 2 ;;
    *) REF="$1" ;;
  esac
  shift
done

[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
[ -d "$APP_DIR/.git" ] || { echo "$APP_DIR is not installed; run bootstrap-sentinel.sh first" >&2; exit 1; }

step() { printf '\n== %s\n' "$*"; }

step "busy check"
busy=0
if [ -f "$DB" ]; then
  tasks="$(python3 - "$DB" <<'PY'
import sqlite3
import sys

con = sqlite3.connect("file:%s?mode=ro" % sys.argv[1], uri=True)
rows = con.execute("select substr(id, 1, 8), pr_number, status from tasks where status in ('accepted', 'in_progress')")
for task_id, pr, status in rows:
    print("  task %s PR #%s is %s" % (task_id, pr, status))
PY
)" || { echo "could not read the task states from $DB" >&2; exit 1; }
  if [ -n "$tasks" ]; then
    busy=1
    echo "tasks with a fix in flight or awaiting verification:"
    echo "$tasks"
  fi
fi
recent="$(journalctl -u pr-sentinel --since '90 seconds ago' --no-pager 2>/dev/null | grep -cE 'api\.cursor\.com/v0/agents|POST /api/webhook/github' || true)"
if [ "${recent:-0}" -gt 0 ]; then
  busy=1
  echo "agent or webhook traffic in the last 90 seconds: $recent lines"
fi
if [ "$busy" -eq 1 ]; then
  if [ "$FORCE" -eq 1 ]; then
    echo "--force given: going ahead anyway"
  else
    echo "refusing to restart pr-sentinel while a fix or verify may be running. Rerun with --force to override." >&2
    exit 4
  fi
else
  echo "idle"
fi

step "code: $REF"
PREV="$(git -C "$APP_DIR" rev-parse HEAD)"
git -C "$APP_DIR" fetch --depth 1 origin "$REF"
NEW="$(git -C "$APP_DIR" rev-parse FETCH_HEAD)"
echo "previous=$PREV new=$NEW"
if [ "$PREV" = "$NEW" ]; then
  echo "already at $NEW: nothing to update, nothing restarted"
  exit 0
fi
changed="$(git -C "$APP_DIR" diff --name-only "$PREV" "$NEW" -- deploy/aws | grep -E '\.(service|conf)$' || true)"
if [ -n "$changed" ]; then
  echo "unit or proxy files changed, so this is not a code-only update. Use bootstrap-sentinel.sh:" >&2
  echo "$changed" >&2
  exit 3
fi
git -C "$APP_DIR" checkout -q --force FETCH_HEAD
printf '%s\n' "$PREV" >"$DATA_DIR/previous-commit"
chown pr-sentinel:pr-sentinel "$DATA_DIR/previous-commit"
chmod 0755 "$APP_DIR"/deploy/aws/*.sh

step "python requirements and import check"
UV="$(command -v uv || true)"
for c in /usr/local/bin/uv /root/.local/bin/uv /home/ubuntu/.local/bin/uv /home/ssm-user/.local/bin/uv; do
  [ -n "$UV" ] || { [ -x "$c" ] && UV="$c"; }
done
[ -n "$UV" ] || { echo "uv not found" >&2; exit 1; }
"$UV" pip install --python "$APP_DIR/.venv/bin/python" --only-binary :all: -r "$APP_DIR/backend/requirements.txt"
"$APP_DIR/.venv/bin/python" -c "import fastapi, uvicorn, discord, tree_sitter, typesafe_sdk; print('imports ok')"

step "restart pr-sentinel"
systemctl restart pr-sentinel
systemctl is-active --quiet pr-sentinel || { echo "pr-sentinel is not active after the restart" >&2; exit 1; }
sleep 25   # discord_ready takes 10-20 s

step "verify"
if ! "$APP_DIR/deploy/aws/verify-sentinel.sh"; then
  echo "verify failed; waiting 20 s for the Discord gateway and checking once more"
  sleep 20
  "$APP_DIR/deploy/aws/verify-sentinel.sh" || {
    echo "verify-sentinel.sh failed after the restart. Roll back with: update-sentinel.sh --force $PREV" >&2
    exit 1
  }
fi
echo
echo "update done: previous=$PREV new=$NEW"
