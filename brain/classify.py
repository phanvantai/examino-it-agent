#!/usr/bin/env python3
"""Examino IT Agent — tier-1 brain (DeepSeek Flash).

Reads new group messages logged by the Zalo bot on Tai's mini PC, asks
DeepSeek Flash to classify each distinct request and draft a short
acknowledgement, then queues replies into the bot's outbox and records
decisions. Escalations (bug / feature) are flagged in the decisions log
for the future Claude Code tier.

Flow rule (Tai, 2026-12-05): EVERY genuine request first gets an
acknowledgement reply ("đã nhận thông tin, sẽ kiểm tra và báo lại").
Only after the ack does stage-2 processing happen (classification,
routing, escalation queue in data/escalations.jsonl).

Runs from the Muse VM because the DeepSeek credential lives in the
Secure Vault connector (custom.deepseek); the bot itself stays a dumb
ears+mouth on the mini PC. State lives next to the bot's data:
  data/flash-state.json      {processedLines, answered: [cliMsgId]}
  data/flash-decisions.jsonl one JSON object per decision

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

HOST = "api.deepseek.com"
PROVIDER = "custom.deepseek"
MODEL = "deepseek-flash"

SSH_BASE = [
    "ssh",
    "-o", "ProxyCommand=python3 /tmp/connect_proxy.py %h %p",
    "-o", "ConnectTimeout=25",
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", "BatchMode=yes",
    "nov@100.92.17.93",
]
REMOTE_DIR = "/home/nov/Developer/examino-it-agent"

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


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def ssh_read(path):
    result = subprocess.run(
        SSH_BASE + [f"cat {path} 2>/dev/null || true"],
        capture_output=True, text=True, timeout=60,
    )
    return result.stdout


def ssh_append(path, text):
    result = subprocess.run(
        SSH_BASE + [f"cat >> {path}"],
        input=text, capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        raise SystemExit(f"ssh append to {path} failed: {result.stderr[:300]}")


def ssh_write(path, text):
    tmp = path + ".tmp"
    result = subprocess.run(
        SSH_BASE + [f"cat > {tmp} && mv {tmp} {path}"],
        input=text, capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        raise SystemExit(f"ssh write to {path} failed: {result.stderr[:300]}")


def deepseek_decide(context_text, sent_text, new_text):
    user = (
        "NGỮ CẢNH HỘI THOẠI GẦN ĐÂY (chỉ để hiểu, không cần xử lý lại):\n"
        f"{context_text}\n\n"
        "NHỮNG CÂU BỘ PHẬN HỖ TRỢ ĐÃ GỬI VÀO GROUP GẦN ĐÂY (để biết yêu cầu "
        "nào đã được tiếp nhận/xác nhận rồi; tin bổ sung cho các yêu cầu đó "
        "áp dụng quy tắc type=info):\n"
        f"{sent_text}\n\n"
        f"TIN NHẮN MỚI CẦN XỬ LÝ:\n{new_text}\n\n"
        "Trả về mảng JSON quyết định cho các yêu cầu trong tin nhắn mới."
    )
    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user},
        ],
        "temperature": 0.2,
        "max_tokens": 3000,
        "response_format": {"type": "json_object"},
    }
    request = urllib.request.Request(
        f"https://{HOST}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    add_surrogate_to_request(request, PROVIDER, allowed_hosts=[HOST])
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=90) as response:
            result = read_json_response(response)
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", "replace")[:500]
        raise SystemExit(f"DeepSeek HTTP {error.code}: {body}") from error
    text = result["choices"][0]["message"]["content"]
    parsed = json.loads(text)
    if isinstance(parsed, str):  # model sometimes wraps JSON in a string
        parsed = json.loads(parsed)
    if isinstance(parsed, dict):  # tolerate {"decisions": [...]} shapes
        for value in parsed.values():
            if isinstance(value, list):
                parsed = value
                break
    if not isinstance(parsed, list):
        raise SystemExit(f"Unexpected DeepSeek output shape: {text[:300]}")
    return parsed, result.get("usage", {}), text


def msg_id(m):
    return str((m.get("rawData") or {}).get("cliMsgId", ""))


def fmt_msg(m):
    return f"[{m.get('time', '?')}] {m.get('senderName', '?')}: {m.get('content', '')} (id={msg_id(m)})"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    raw_lines = [ln for ln in ssh_read(f"{REMOTE_DIR}/data/messages.jsonl").splitlines() if ln.strip()]
    messages = [json.loads(ln) for ln in raw_lines]

    state_raw = ssh_read(f"{REMOTE_DIR}/data/flash-state.json").strip()
    state = json.loads(state_raw) if state_raw else {"processedLines": 0, "answered": []}
    processed = state.get("processedLines", 0)

    # Seed answered ids from the old Phoenix-brain checkpoint so the
    # follow-up rule knows what was already acknowledged.
    old_raw = ssh_read(f"{REMOTE_DIR}/data/phoenix-checkpoint.json").strip()
    answered = set(state.get("answered", []))
    if old_raw:
        answered |= set(json.loads(old_raw).get("answered", []))

    if processed >= len(messages):
        print(json.dumps({"status": "no_new", "total": len(messages)}))
        return

    context = messages[max(0, processed - 15):processed]
    new_msgs = messages[processed:]
    context_text = "\n".join(fmt_msg(m) for m in context) or "(chưa có)"
    new_text = "\n".join(fmt_msg(m) for m in new_msgs)

    sent_lines = [ln for ln in ssh_read(f"{REMOTE_DIR}/data/sent.jsonl").splitlines() if ln.strip()]
    sent_entries = [json.loads(ln) for ln in sent_lines][-10:]
    sent_text = "\n".join(
        f"[{s.get('time', '?')}] HỖ TRỢ: {s.get('msg', '')}" for s in sent_entries
    ) or "(chưa gửi câu nào)"

    decisions, usage, raw_text = deepseek_decide(context_text, sent_text, new_text)
    by_id = {msg_id(m): m for m in new_msgs}

    previously_answered = set(answered)
    outbox_lines = []
    decision_rows = []
    escalation_lines = []
    for d in decisions:
        row = dict(d)
        row["usage"] = usage
        decision_rows.append(row)
        if d.get("escalate"):
            src = by_id.get(str(d.get("cliMsgId"))) or (new_msgs[-1] if new_msgs else {})
            escalation_lines.append(json.dumps({
                "cliMsgId": d.get("cliMsgId"),
                "type": d.get("type"),
                "summary": d.get("summary"),
                "urgency": d.get("urgency"),
                "groupId": src.get("groupId"),
                "status": "queued",
            }, ensure_ascii=False))
        if d.get("action") == "reply" and d.get("draft"):
            if str(d.get("cliMsgId")) in previously_answered:
                row["skipped"] = "already answered earlier"
                continue
            target = by_id.get(str(d.get("cliMsgId")))
            if target is None:
                row["error"] = "cliMsgId not in new messages"
                continue
            outbox_lines.append(json.dumps({
                "groupId": target.get("groupId"),
                "msg": d["draft"],
                "quoteData": target.get("rawData"),
            }, ensure_ascii=False))
            answered.add(str(d.get("cliMsgId")))

    print(json.dumps({
        "status": "dry_run" if args.dry_run else "applied",
        "new_messages": len(new_msgs),
        "decisions": decision_rows,
        "queued_replies": len(outbox_lines),
        "raw_model_output": raw_text[:1200] if args.dry_run else None,
    }, indent=2, ensure_ascii=False))

    if args.dry_run:
        return

    if outbox_lines:
        ssh_append(f"{REMOTE_DIR}/data/outbox.jsonl", "\n".join(outbox_lines) + "\n")
    if decision_rows:
        ssh_append(
            f"{REMOTE_DIR}/data/flash-decisions.jsonl",
            "\n".join(json.dumps(r, ensure_ascii=False) for r in decision_rows) + "\n",
        )
    if escalation_lines:
        ssh_append(
            f"{REMOTE_DIR}/data/escalations.jsonl",
            "\n".join(escalation_lines) + "\n",
        )
    state["processedLines"] = len(messages)
    state["answered"] = sorted(answered)
    ssh_write(f"{REMOTE_DIR}/data/flash-state.json", json.dumps(state, indent=2))


if __name__ == "__main__":
    main()
