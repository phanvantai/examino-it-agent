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

# Retry loop (Tai duyệt 2026-12-18): on 2026-12-16 the mini PC
# rebooted, autostart ran before DNS was ready, login died with
# ENOTFOUND and the bot stayed down two days. Any exit now restarts
# after 30s; the flock above still prevents a second supervisor.
while true; do
  echo "$(date -Is) [run-bot] starting bot (supervisor pid $$)" >> service.log
  node src/index.js >> service.log 2>&1
  code=$?
  echo "$(date -Is) [run-bot] bot exited (code $code), restarting in 30s" >> service.log
  sleep 30
done
