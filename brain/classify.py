#!/usr/bin/env python3
"""Examino IT Agent — tier-1 brain (DeepSeek Flash).

Reads new group messages logged by the Zalo bot on Tai's mini PC, asks
DeepSeek Flash to classify each distinct request and draft a short
acknowledgement, then queues replies into the bot's outbox and records
decisions. Escalations (bug / feature) go to a separate queue for the
future Claude Code tier.

Flow rule (Tai, 2026-12-05): EVERY genuine request first gets an
acknowledgement reply ("đã nhận thông tin, sẽ kiểm tra và báo lại").
Only after the ack does stage-2 processing happen (classification,
routing, escalation queue in data/escalations.jsonl).

Runs from the Muse VM because the DeepSeek credential lives in the
Secure Vault connector (custom.deepseek); the bot itself stays a dumb
ears+mouth on the mini PC. State lives next to the bot's data:
  data/flash-state.json      {processedLines, answered: [cliMsgId]}
  data/flash-decisions.jsonl one JSON object per decision
  data/escalations.jsonl     one JSON object per escalated request

Usage:
  classify.py [--dry-run]
"""
import argparse
import json
import subprocess
import sys
import urllib.error
import urllib.request

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import add_surrogate_to_request, read_json_response

# --- Config ---------------------------------------------------------------

DEEPSEEK_HOST = "api.deepseek.com"
CONNECTOR = "custom.deepseek"
MODEL = "deepseek-flash"

SSH_TARGET = "nov@100.92.17.93"
SSH_COMMAND = [
    "ssh",
    "-o", "ProxyCommand=python3 /tmp/connect_proxy.py %h %p",
    "-o", "ConnectTimeout=25",
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", "BatchMode=yes",
    SSH_TARGET,
]
REMOTE_DIR = "/home/nov/Developer/examino-it-agent"
MESSAGES_PATH = f"{REMOTE_DIR}/data/messages.jsonl"
SENT_PATH = f"{REMOTE_DIR}/data/sent.jsonl"
OUTBOX_PATH = f"{REMOTE_DIR}/data/outbox.jsonl"
STATE_PATH = f"{REMOTE_DIR}/data/flash-state.json"
DECISIONS_PATH = f"{REMOTE_DIR}/data/flash-decisions.jsonl"
ESCALATIONS_PATH = f"{REMOTE_DIR}/data/escalations.jsonl"

CONTEXT_MESSAGES = 15   # earlier messages included as conversation context
RECENT_SENT = 10        # bot replies included so follow-ups are recognised

SYSTEM_PROMPT = """Bạn là bộ phận hỗ trợ (IT support) của nền tảng Examino, theo dõi một group Zalo hỗ trợ của các trung tâm ngoại ngữ. Nhiệm vụ: đọc các tin nhắn MỚI trong group, gom các tin liên tiếp cùng một vấn đề thành một yêu cầu, và quyết định cách xử lý cho từng yêu cầu.

Với mỗi yêu cầu, trả về một object JSON:
- "cliMsgId": id của tin nhắn CUỐI CÙNG thuộc yêu cầu đó (để trích dẫn khi trả lời).
- "type": "bug" (báo lỗi/sự cố), "howto" (hỏi cách dùng), "feature" (xin/đề xuất chức năng), "info" (bổ sung thông tin cho yêu cầu đã được tiếp nhận trước đó), "other" (xã giao, không cần xử lý).
- "summary": tóm tắt yêu cầu trong 1 câu tiếng Việt.
- "urgency": "low" | "normal" | "high" (high = ảnh hưởng vận hành ngay, nhiều người bị).
- "escalate": true nếu là bug hoặc feature (cần kỹ thuật xử lý), ngược lại false.
- "action": "reply" hoặc "silent".
- "draft": câu trả lời nếu action="reply".

Quy tắc trả lời (rất quan trọng — luồng 2 giai đoạn):
- GIAI ĐOẠN 1 (ack): MỌI yêu cầu thật (bug, howto, feature, và cả tin bổ sung type="info") đều được trả lời xác nhận tiếp nhận. Chỉ tin xã giao/cảm ơn/chào hỏi (type="other") mới "silent".
- Draft của giai đoạn 1 chỉ làm ĐÚNG một việc: xác nhận đã nhận được thông tin, nêu lại đúng vấn đề cụ thể người dùng nói, và cho biết bên em sẽ kiểm tra rồi báo lại. KHÔNG trả lời chuyên môn, KHÔNG hỏi thêm thông tin, KHÔNG bịa thông tin sản phẩm, KHÔNG hứa thời hạn cụ thể ở bước này — mọi xử lý nội dung thuộc giai đoạn 2 phía sau.
- Draft phải NGẮN: tối đa 1-2 câu ngắn, khoảng 40 từ, giọng hỗ trợ, xưng "bên em". Ví dụ đạt chuẩn: "Bên em đã nhận được thông tin về lỗi điểm danh lớp IELTS 11 K2 ạ. Bên em sẽ kiểm tra và báo lại mình sớm nhất."

Chỉ trả về một mảng JSON các object, không thêm chữ nào khác."""


# --- Remote file access (the bot's data lives on the mini PC) --------------

class Remote:
    """Thin wrapper over ssh for reading and writing the bot's files."""

    def run(self, command, stdin=""):
        result = subprocess.run(
            SSH_COMMAND + [command],
            input=stdin, capture_output=True, text=True, timeout=60,
        )
        if result.returncode != 0:
            raise SystemExit(f"ssh failed ({command[:40]}...): {result.stderr[:300]}")
        return result.stdout

    def read(self, path):
        return self.run(f"cat {path} 2>/dev/null || true")

    def read_jsonl(self, path):
        return [json.loads(line) for line in self.read(path).splitlines() if line.strip()]

    def append_jsonl(self, path, rows):
        if rows:
            text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
            self.run(f"cat >> {path}", stdin=text)

    def write_json(self, path, data):
        tmp = path + ".tmp"
        self.run(f"cat > {tmp} && mv {tmp} {path}", stdin=json.dumps(data, indent=2))


# --- Messages ---------------------------------------------------------------

def message_id(message):
    """The Zalo client message id lives inside rawData."""
    return str((message.get("rawData") or {}).get("cliMsgId", ""))


def format_message(message):
    return (
        f"[{message.get('time', '?')}] {message.get('senderName', '?')}: "
        f"{message.get('content', '')} (id={message_id(message)})"
    )


def format_sent(entry):
    return f"[{entry.get('time', '?')}] HỖ TRỢ: {entry.get('msg', '')}"


# --- DeepSeek ---------------------------------------------------------------

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def build_user_prompt(context, sent, new_messages):
    return (
        "NGỮ CẢNH HỘI THOẠI GẦN ĐÂY (chỉ để hiểu, không cần xử lý lại):\n"
        f"{context}\n\n"
        "NHỮNG CÂU BỘ PHẬN HỖ TRỢ ĐÃ GỬI VÀO GROUP GẦN ĐÂY (để biết yêu cầu "
        "nào đã được tiếp nhận/xác nhận rồi; tin bổ sung cho các yêu cầu đó "
        "áp dụng quy tắc type=info):\n"
        f"{sent}\n\n"
        f"TIN NHẮN MỚI CẦN XỬ LÝ:\n{new_messages}\n\n"
        "Trả về mảng JSON quyết định cho các yêu cầu trong tin nhắn mới."
    )


def parse_decisions(text):
    """DeepSeek sometimes wraps its JSON in a string, or in an object."""
    cleaned = text.strip()
    if cleaned.startswith("```"):  # tolerate markdown code fences
        cleaned = cleaned.strip("`")
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, str):
            parsed = json.loads(parsed)
    except json.JSONDecodeError as error:
        raise SystemExit(
            f"DeepSeek did not return valid JSON ({error}). "
            f"Output starts with: {text[:200]!r}"
        ) from error
    if isinstance(parsed, dict):
        for value in parsed.values():
            if isinstance(value, list):
                parsed = value
                break
    if not isinstance(parsed, list):
        raise SystemExit(f"Unexpected DeepSeek output shape: {text[:300]}")
    return parsed


def call_deepseek(payload):
    request = urllib.request.Request(
        f"https://{DEEPSEEK_HOST}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    add_surrogate_to_request(request, CONNECTOR, allowed_hosts=[DEEPSEEK_HOST])
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=90) as response:
            return read_json_response(response)
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", "replace")[:500]
        raise SystemExit(f"DeepSeek HTTP {error.code}: {body}") from error


def ask_deepseek(context, sent, new_messages):
    """Returns (decisions, usage) for the batch of new messages.

    deepseek-flash is a reasoning model and its reasoning length varies a
    lot: occasionally the trace eats the whole output budget and the reply
    comes back empty. One retry with a generous budget absorbs that.
    """
    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_user_prompt(context, sent, new_messages)},
        ],
        "temperature": 0.2,
        "max_tokens": 6000,
        "response_format": {"type": "json_object"},
    }
    for attempt in (1, 2):
        result = call_deepseek(payload)
        text = result["choices"][0]["message"]["content"]
        if text and text.strip():
            return parse_decisions(text), result.get("usage", {})
        if attempt == 2:
            raise SystemExit(
                "DeepSeek returned an empty reply twice — the reasoning "
                "trace ate the whole output budget. Usage: "
                f"{json.dumps(result.get('usage', {}))}"
            )


# --- Applying decisions -----------------------------------------------------

def apply_decisions(decisions, new_messages, already_answered):
    """Turns decisions into outbox entries, log rows and escalation rows.

    Returns (outbox, decision_rows, escalations, answered_ids).
    A reply is never queued twice for the same message id.
    """
    by_id = {message_id(m): m for m in new_messages}
    outbox, decision_rows, escalations = [], [], []
    answered = set(already_answered)

    for decision in decisions:
        row = dict(decision)
        decision_rows.append(row)
        target_id = str(decision.get("cliMsgId"))
        target = by_id.get(target_id)

        if decision.get("escalate"):
            escalations.append({
                "cliMsgId": decision.get("cliMsgId"),
                "type": decision.get("type"),
                "summary": decision.get("summary"),
                "urgency": decision.get("urgency"),
                "groupId": (target or {}).get("groupId"),
                "status": "queued",
            })

        if decision.get("action") != "reply" or not decision.get("draft"):
            continue
        if target_id in already_answered:
            row["skipped"] = "already answered earlier"
            continue
        if target is None:
            row["error"] = "cliMsgId not in new messages"
            continue
        outbox.append({
            "groupId": target.get("groupId"),
            "msg": decision["draft"],
            "quoteData": target.get("rawData"),
        })
        answered.add(target_id)

    return outbox, decision_rows, escalations, answered


# --- Main -------------------------------------------------------------------

def load_state(remote):
    raw = remote.read(STATE_PATH).strip()
    return json.loads(raw) if raw else {"processedLines": 0, "answered": []}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="print decisions without writing anything")
    args = parser.parse_args()

    remote = Remote()
    messages = remote.read_jsonl(MESSAGES_PATH)
    state = load_state(remote)
    processed = state.get("processedLines", 0)

    if processed >= len(messages):
        print(json.dumps({"status": "no_new", "total": len(messages)}))
        return

    new_messages = messages[processed:]
    context = messages[max(0, processed - CONTEXT_MESSAGES):processed]
    sent = remote.read_jsonl(SENT_PATH)[-RECENT_SENT:]

    decisions, usage = ask_deepseek(
        context="\n".join(format_message(m) for m in context) or "(chưa có)",
        sent="\n".join(format_sent(s) for s in sent) or "(chưa gửi câu nào)",
        new_messages="\n".join(format_message(m) for m in new_messages),
    )
    outbox, decision_rows, escalations, answered = apply_decisions(
        decisions, new_messages, set(state.get("answered", []))
    )

    print(json.dumps({
        "status": "dry_run" if args.dry_run else "applied",
        "new_messages": len(new_messages),
        "decisions": decision_rows,
        "queued_replies": len(outbox),
        "escalations": len(escalations),
        "usage": usage,
    }, indent=2, ensure_ascii=False))

    if args.dry_run:
        return

    remote.append_jsonl(OUTBOX_PATH, outbox)
    remote.append_jsonl(DECISIONS_PATH, decision_rows)
    remote.append_jsonl(ESCALATIONS_PATH, escalations)
    state["processedLines"] = len(messages)
    state["answered"] = sorted(answered)
    remote.write_json(STATE_PATH, state)


if __name__ == "__main__":
    main()
