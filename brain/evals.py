#!/usr/bin/env python3
"""Eval runner for the Examino IT Agent brain (lesson 2026-12-14).

Runs the fixed case set in evals/cases.json against the live classify
prompt and retrieval pipeline, WITHOUT touching production state:
classify decisions come from ask_deepseek directly (no outbox, no
state writes), retrieval is read-only. Each stage is scored on its
own so a score drop says which stage broke:

  classify   type / op / escalate / ack-vs-silent vs expectation
  retrieval  expected source present within top N fused chunks

Infrastructure failures (empty model reply, network) count as
"error", separate from "fail" — the bot did not answer wrong, the
run itself broke. Every run appends one JSON line to
data/eval-runs.jsonl so scores compare across prompt/retrieval
changes. Cases come from real production traffic; add one every
time the bot errs, never delete one (regressions must stay visible).

Run on the mini PC:  python3 brain/evals.py [--case <id>]
"""

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import answer  # noqa: E402
import classify  # noqa: E402

AGENT_HOME = Path(classify.AGENT_HOME)
CASES_PATH = AGENT_HOME / "evals" / "cases.json"
RUNS_PATH = AGENT_HOME / "data" / "eval-runs.jsonl"


def fake_message(raw, index):
    raw_data = {"cliMsgId": f"eval-{index}"}
    if raw.get("mentions"):
        raw_data["mentions"] = raw["mentions"]
    return {
        "time": "2026-01-01T00:00:00+07:00",
        "senderId": "eval-sender",
        "senderName": raw.get("senderName", "?"),
        "content": raw["content"],
        "rawData": raw_data,
    }


def run_classify(case):
    context = [fake_message(m, i) for i, m in enumerate(case.get("context", []))]
    sent = [
        {"time": "2026-01-01T00:00:00+07:00", "msg": s["msg"]}
        for s in case.get("sent", [])
    ]
    new = [fake_message(m, 100 + i) for i, m in enumerate(case["messages"])]
    # Production code guard (Tai, 2026-12-26): messages @-tagging only
    # other people never reach Flash. Mirror it here so the eval
    # scores what production would do, not just the prompt.
    support_ids = classify.load_operators(classify.LocalStore()) | {
        classify.BOT_SENDER_ID
    }
    new = [m for m in new if not classify.tagged_other_only(m, support_ids)]
    if not new:
        return {"type": "other", "action": "silent", "escalate": False}, {}
    decisions, usage = classify.ask_deepseek(
        context="\n".join(classify.format_message(m) for m in context) or "(chưa có)",
        sent="\n".join(classify.format_sent(s) for s in sent) or "(chưa gửi câu nào)",
        new_messages="\n".join(classify.format_message(m) for m in new),
    )
    if not decisions:
        return None, usage
    # The case expectation describes the last message's request; the
    # model may group a burst into one decision, so take the last.
    return decisions[-1], usage


def score_classify(case, decision):
    expect = case["expectClassify"]
    checks = {}
    if "type" in expect:
        checks["type"] = decision.get("type") == expect["type"]
    if "typeAny" in expect:
        # Score behavior, not label, where two labels act identically
        # in production (info and other both stay silent).
        checks["type"] = decision.get("type") in expect["typeAny"]
    if "op" in expect:
        checks["op"] = decision.get("op") == expect["op"]
    if "escalate" in expect:
        checks["escalate"] = bool(decision.get("escalate")) == expect["escalate"]
    if "cancelPending" in expect:
        checks["cancelPending"] = bool(
            decision.get("cancelPending")) == expect["cancelPending"]
    if "ack" in expect:
        # Code guard: info supplements never queue a reply, whatever
        # the model drafted. Score what production would send.
        would_reply = decision.get("type") != "info" and bool(
            (decision.get("draft") or "").strip()
        ) and decision.get("action") != "silent"
        checks["ack"] = would_reply == expect["ack"]
    return checks


def run_retrieval(case):
    expect = case["expectRetrieval"]
    result = answer.retrieve(answer.LocalStore(), expect["question"])
    sources = [c["source"] for c in result["chunks"]]
    top = sources[: expect.get("withinTop", 3)]
    hit = any(expect["sourceContains"] in s for s in top)
    return hit, sources, result.get("rewrittenQuery")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--case", help="run only this case id")
    args = parser.parse_args()

    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))["cases"]
    if args.case:
        cases = [c for c in cases if c["id"] == args.case]
        if not cases:
            raise SystemExit(f"no case with id {args.case}")

    started = time.time()
    rows = []
    totals = {"classify": [0, 0], "retrieval": [0, 0]}  # pass, scored
    errors = 0
    for case in cases:
        row = {"id": case["id"]}
        try:
            decision, usage = run_classify(case)
            if decision is None:
                row["classify"] = {"status": "error", "detail": "no decisions"}
                errors += 1
            else:
                checks = score_classify(case, decision)
                passed = all(checks.values())
                row["classify"] = {
                    "status": "pass" if passed else "fail",
                    "checks": checks,
                    "actual": {
                        k: decision.get(k)
                        for k in ("type", "op", "escalate", "action")
                    },
                    "expected": case["expectClassify"],
                }
                totals["classify"][1] += 1
                totals["classify"][0] += passed
            row["usage"] = usage
        except (Exception, SystemExit) as error:  # noqa: BLE001 — eval must report, not die
            row["classify"] = {"status": "error", "detail": str(error)[:300]}
            errors += 1

        if case.get("expectRetrieval"):
            try:
                hit, sources, rewritten = run_retrieval(case)
                row["retrieval"] = {
                    "status": "pass" if hit else "fail",
                    "sources": sources,
                    "rewrittenQuery": rewritten,
                }
                totals["retrieval"][1] += 1
                totals["retrieval"][0] += hit
            except (Exception, SystemExit) as error:  # noqa: BLE001
                row["retrieval"] = {"status": "error", "detail": str(error)[:300]}
                errors += 1
        rows.append(row)
        mark = {"pass": "PASS", "fail": "FAIL", "error": "ERR "}
        line = f"[{mark[row['classify']['status']]}] classify  {case['id']}"
        if "retrieval" in row:
            line += f"   [{mark[row['retrieval']['status']]}] retrieval"
        print(line)

    summary = {
        "time": datetime.now(timezone.utc).isoformat(),
        "seconds": round(time.time() - started, 1),
        "classify": f"{totals['classify'][0]}/{totals['classify'][1]}",
        "retrieval": f"{totals['retrieval'][0]}/{totals['retrieval'][1]}",
        "errors": errors,
        "cases": rows,
    }
    RUNS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with RUNS_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(summary, ensure_ascii=False) + "\n")
    print(json.dumps({k: summary[k] for k in
                      ("seconds", "classify", "retrieval", "errors")},
                     ensure_ascii=False))
    for row in rows:
        for stage in ("classify", "retrieval"):
            detail = row.get(stage)
            if detail and detail["status"] != "pass":
                print(f"\n{row['id']} [{stage}] {detail['status']}: "
                      f"{json.dumps(detail, ensure_ascii=False)[:600]}")


if __name__ == "__main__":
    main()
