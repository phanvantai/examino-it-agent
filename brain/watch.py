#!/usr/bin/env python3
"""Examino IT Agent — brain watcher (runs ON the mini PC).

Watches the bot's message log. When new group messages arrive, it
waits until the group has been quiet for QUIET_SECONDS — Tai's rule:
a burst of messages is batched into ONE processing pass instead of
being answered piecemeal — then runs classify.py once for the whole
batch, followed by answer.py for stage-2 drafts. Then it goes back
to watching. Started by brain/run-brain.sh (cron @reboot / by hand).
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime

AGENT_HOME = os.environ.get(
    "EXAMINO_AGENT_HOME", "/home/nov/Developer/examino-it-agent")
MESSAGES_PATH = f"{AGENT_HOME}/data/messages.jsonl"
STATE_PATH = f"{AGENT_HOME}/data/flash-state.json"
LOG_PATH = f"{AGENT_HOME}/data/brain.log"
EXAMINO_DIR = "/home/nov/Developer/examino"
QUIET_SECONDS = 180   # silence after the latest message before processing
POLL_SECONDS = 10


SEGMENT_BYTES = 10_000_000   # roll brain.log into a segment at 10 MB


def log(text):
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    with open(LOG_PATH, "a", encoding="utf-8") as handle:
        handle.write(f"{stamp} [watch] {text}\n")


def segment_log():
    """Split brain.log by size WITHOUT losing history (Tai's rule,
    2026-12-10): once the active file passes SEGMENT_BYTES it is
    renamed to data/brain-<timestamp>.log and a fresh brain.log
    starts. Segments are kept forever — the full history is the data
    future flow improvements are built from. Only called between
    processing cycles, never while a brain script is writing."""
    try:
        if os.path.getsize(LOG_PATH) > SEGMENT_BYTES:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            target = f"{AGENT_HOME}/data/brain-{stamp}.log"
            os.replace(LOG_PATH, target)
            log(f"brain.log segmented -> {os.path.basename(target)}")
    except FileNotFoundError:
        pass


def line_count(path):
    try:
        with open(path, "rb") as handle:
            return sum(1 for _ in handle)
    except FileNotFoundError:
        return 0


def processed_lines():
    try:
        with open(STATE_PATH, encoding="utf-8") as handle:
            return json.load(handle).get("processedLines", 0)
    except (FileNotFoundError, json.JSONDecodeError):
        return 0


def git(*args):
    return subprocess.run(
        ["git", "-C", EXAMINO_DIR, *args],
        capture_output=True, text=True, timeout=120,
    )


def examino_repo_fresh():
    """Stage 2 must draft from the latest production docs (Tai's rule,
    2026-12-06): the Examino clone must sit on main, clean, and be
    fast-forwarded to origin/main before answer.py runs. Returns True
    when fresh; otherwise logs the reason and stage 2 is skipped for
    this cycle (stage 1 still runs)."""
    try:
        branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if branch != "main":
            log(f"stage2 skipped: examino repo on branch {branch!r}, not main")
            return False
        if git("status", "--porcelain").stdout.strip():
            log("stage2 skipped: examino repo working tree is dirty")
            return False
        git("fetch", "origin", "main")
        local = git("rev-parse", "HEAD").stdout.strip()
        remote = git("rev-parse", "origin/main").stdout.strip()
        if local != remote:
            pulled = git("pull", "--ff-only", "origin", "main")
            if pulled.returncode != 0:
                log("stage2 skipped: examino repo cannot fast-forward: "
                    + pulled.stderr.strip()[:200])
                return False
            log(f"examino repo fast-forwarded to {remote[:8]}")
        return True
    except Exception as error:  # noqa: BLE001 — freshness must never crash the loop
        log(f"stage2 skipped: freshness check failed ({error})")
        return False


def run_brain():
    log("running classify.py")
    with open(LOG_PATH, "a", encoding="utf-8") as handle:
        result = subprocess.run(
            [sys.executable, f"{AGENT_HOME}/brain/classify.py"],
            stdout=handle, stderr=handle, cwd=AGENT_HOME,
        )
    log(f"classify.py exited {result.returncode}")
    if examino_repo_fresh():
        log("running answer.py")
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            result = subprocess.run(
                [sys.executable, f"{AGENT_HOME}/brain/answer.py"],
                stdout=handle, stderr=handle, cwd=AGENT_HOME,
            )
        log(f"answer.py exited {result.returncode}")


def main():
    segment_log()
    log("watcher started")
    last_mtime = None
    last_change = 0.0
    while True:
        try:
            mtime = os.path.getmtime(MESSAGES_PATH)
        except FileNotFoundError:
            mtime = None
        if mtime != last_mtime:
            last_mtime = mtime
            last_change = time.time()
        pending = line_count(MESSAGES_PATH) - processed_lines()
        if pending > 0 and time.time() - last_change >= QUIET_SECONDS:
            log(f"{pending} unprocessed message(s), group quiet for "
                f"{QUIET_SECONDS}s — processing the batch")
            segment_log()
            run_brain()
            log("cycle done; unprocessed remaining: "
                f"{line_count(MESSAGES_PATH) - processed_lines()}")
            # Messages that arrived during the run get their own
            # quiet window before the next pass.
            last_change = time.time()
            last_mtime = None
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
