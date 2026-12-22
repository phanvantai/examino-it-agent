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
import re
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
VAULT_DIR = "/home/nov/Developer/examino-brain"
VAULT_INDEXED_PATH = f"{AGENT_HOME}/data/vault-indexed-commit"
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


def vault_fresh():
    """Pull the second-brain vault before stage 2 so notes Tai edited
    on his Mac are live within minutes. Keyword retrieval reads the
    vault files directly, so a pull is enough for new notes to be
    findable; the semantic index is rebuilt in the background when
    the vault moves (atomic swap at the end, old index serves until
    then). Never blocks stage 2: on any failure the existing vault
    copy is used and the reason is logged."""
    try:
        def vgit(*args):
            return subprocess.run(
                ["git", "-C", VAULT_DIR, *args],
                capture_output=True, text=True, timeout=120,
            )
        vgit("fetch", "origin", "main")
        local = vgit("rev-parse", "HEAD").stdout.strip()
        remote = vgit("rev-parse", "origin/main").stdout.strip()
        if local and remote and local != remote:
            pulled = vgit("pull", "--ff-only", "origin", "main")
            if pulled.returncode != 0:
                log("vault pull failed, using existing copy: "
                    + pulled.stderr.strip()[:200])
                return
            log(f"vault fast-forwarded to {remote[:8]}")
            local = remote
        # Compare against the vaultCommit actually inside the index,
        # not a state file written at spawn time: on 2026-12-11 the
        # rebuild died on the embedding free-tier daily quota after
        # the state file was already marked, so it never retried and
        # two approved notes stayed unindexed for 11 days (found via
        # eval retrieval failure, 2026-12-22).
        indexed = ""
        try:
            with open(f"{AGENT_HOME}/data/doc-index.json",
                      encoding="utf-8") as handle:
                head = handle.read(2000)
            match = re.search(r'"vaultCommit":\s*"([0-9a-f]+)"', head)
            indexed = match.group(1) if match else ""
        except FileNotFoundError:
            pass
        if local and local != indexed:
            running = subprocess.run(
                ["pgrep", "-f", "brain/build_inde[x].py"],
                capture_output=True, text=True).stdout.strip()
            if running:
                log("index rebuild already running, skipping")
                return
            with open(f"{AGENT_HOME}/data/build-index.log", "a",
                      encoding="utf-8") as handle:
                subprocess.Popen(
                    [sys.executable, f"{AGENT_HOME}/brain/build_index.py"],
                    stdout=handle, stderr=handle, cwd=AGENT_HOME,
                    start_new_session=True,
                )
            log(f"index vaultCommit {indexed[:8] or 'none'} != vault "
                f"{local[:8]}; index rebuild started in background")
    except Exception as error:  # noqa: BLE001 — vault must never crash the loop
        log(f"vault refresh failed ({error}); using existing copy")


def run_brain():
    log("running classify.py")
    with open(LOG_PATH, "a", encoding="utf-8") as handle:
        result = subprocess.run(
            [sys.executable, f"{AGENT_HOME}/brain/classify.py"],
            stdout=handle, stderr=handle, cwd=AGENT_HOME,
        )
    log(f"classify.py exited {result.returncode}")
    if examino_repo_fresh():
        vault_fresh()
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
