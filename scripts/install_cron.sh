#!/usr/bin/env bash
# Schedule the agent to run every Monday and Thursday at 09:00 local time.
#
# Note: the full pipeline is interactive (it asks for your approval before
# applying or sending messages). For an unattended scheduled run, this uses
# `run --dry-run`, which discovers and scores roles and logs them — you then
# do the interactive apply step yourself when you sit down. Edit the line
# below if you prefer a different cadence or a notification hook.
#
# Usage:  bash scripts/install_cron.sh
#         bash scripts/install_cron.sh --remove
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
LOG="$PROJECT_DIR/data/cron.log"
MARKER="# job-search-agent"

# Mon (1) and Thu (4) at 09:00.
CRON_LINE="0 9 * * 1,4 cd $PROJECT_DIR && $PYTHON cli.py run --dry-run >> $LOG 2>&1 $MARKER"

remove() {
  crontab -l 2>/dev/null | grep -v "$MARKER" | crontab - || true
  echo "Removed job-search-agent cron entries."
}

if [[ "${1:-}" == "--remove" ]]; then
  remove
  exit 0
fi

# Replace any existing entry, then add the fresh one.
( crontab -l 2>/dev/null | grep -v "$MARKER" ; echo "$CRON_LINE" ) | crontab -
echo "Installed cron job (Mon & Thu 09:00):"
echo "  $CRON_LINE"
echo "Logs -> $LOG"
echo
echo "macOS note: cron works, but launchd is the native option. You may need to"
echo "grant your terminal Full Disk Access for cron to run headless browsers."
