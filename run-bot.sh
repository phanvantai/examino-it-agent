#!/usr/bin/env bash
# Examino IT Agent — Zalo bot (ears and mouth), runs ON the mini PC.
#
# Starts src/index.js with the saved Zalo session. Started by cron
# @reboot and by hand with:
#   nohup ./run-bot.sh >/dev/null 2>&1 &
# Added 2026-12-13 after a mini PC reboot left the bot down for hours:
# the brain had @reboot autostart, the bot did not. A flock guard
# keeps a second copy from running alongside (Zalo allows only one
# web listener per account).
set -u
cd /home/nov/Developer/examino-it-agent
mkdir -p data

exec 9>data/bot.lock
if ! flock -n 9; then
  echo "$(date -Is) [run-bot] another bot is already running, exiting" >> service.log
  exit 0
fi

echo "$(date -Is) [run-bot] starting bot (pid $$)" >> service.log
exec node src/index.js >> service.log 2>&1
