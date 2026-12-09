#!/usr/bin/env bash
# Examino IT Agent — local brain, runs ON the mini PC.
#
# Starts brain/watch.py: it listens for new group messages, waits for
# 3 minutes of quiet after the latest one, then processes the whole
# batch once (classify.py, then answer.py for stage-2 drafts — posting
# still needs Tai's approval via `answer.py --post`). Started by cron
# @reboot and by hand with:
#   nohup brain/run-brain.sh >/dev/null 2>&1 &
# A flock guard keeps a second copy from running alongside.
set -u
cd /home/nov/Developer/examino-it-agent

exec 9>data/brain.lock
if ! flock -n 9; then
  echo "$(date -Is) another brain loop is already running, exiting" >> data/brain.log
  exit 0
fi

echo "$(date -Is) brain watcher starting (pid $$)" >> data/brain.log
exec python3 brain/watch.py
