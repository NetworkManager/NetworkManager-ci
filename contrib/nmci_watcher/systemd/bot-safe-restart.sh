#!/usr/bin/env bash
# Restart the nmci-watcher bot WITHOUT killing a running job.
# Usage: bot-safe-restart.sh [--force]
set -u
RUNNING="$HOME/nmci-watch/running.json"
if [ -f "$RUNNING" ]; then
    desc=$(python3 -c "import json,sys; print(json.load(open('$RUNNING')).get('desc',''))" 2>/dev/null || echo "")
    if [ -n "$desc" ] && [ "${1:-}" != "--force" ]; then
        echo "REFUSING: a job is running: $desc"
        echo "Wait for it to finish, or use --force to restart anyway (the job is lost)."
        exit 1
    fi
fi
systemctl --user restart nmci-watcher-bot.service
echo "bot restarted"
