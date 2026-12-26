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

Help desk actions (Tai, 2026-12-07): a request can also be a data
operation for a center (invite a student/teacher, fix a member's name).
Safe actions follow a confirm-first flow: Flash extracts the params,
the bot restates the operation in the group, and only when the SAME
requester confirms does this script execute it via brain/actions.py on
the mini PC (which calls the center's Examino API). Sensitive actions
(delete/merge/billing) never run through the group — they escalate to
Tai like bugs/features. Executed actions are reported back to Tai.

Runs ON the mini PC, next to the bot (Tai, 2026-12-09: the brain moved
home so the service runs independently of Phoenix's connection). The
DeepSeek key lives in .secrets/brain.env on the mini PC. State lives
next to the bot's data:
  data/flash-state.json      {processedLines, answered: [cliMsgId]}
  data/flash-decisions.jsonl one JSON object per decision
  data/escalations.jsonl     one JSON object per escalated request
  data/action-state.json     {pending: [actions awaiting confirmation]}
  data/action-log.jsonl      one JSON object per executed/cancelled action

Usage:
  classify.py [--dry-run]
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from messaging import outbox_entries  # noqa: E402

# --- Config ---------------------------------------------------------------

DEEPSEEK_HOST = "api.deepseek.com"
MODEL = "deepseek-flash"

AGENT_HOME = os.environ.get(
    "EXAMINO_AGENT_HOME", "/home/nov/Developer/examino-it-agent")
SECRETS_PATH = f"{AGENT_HOME}/.secrets/brain.env"
REMOTE_DIR = AGENT_HOME

_SECRETS = None


def load_secrets():
    global _SECRETS
    if _SECRETS is None:
        _SECRETS = {}
        try:
            with open(SECRETS_PATH, encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        key, value = line.split("=", 1)
                        _SECRETS[key.strip()] = value.strip()
        except FileNotFoundError:
            pass
    return _SECRETS


def secret(name):
    value = load_secrets().get(name) or os.environ.get(name)
    if not value:
        raise SystemExit(f"missing {name} in {SECRETS_PATH}")
    return value
MESSAGES_PATH = f"{REMOTE_DIR}/data/messages.jsonl"
SENT_PATH = f"{REMOTE_DIR}/data/sent.jsonl"
OUTBOX_PATH = f"{REMOTE_DIR}/data/outbox.jsonl"
STATE_PATH = f"{REMOTE_DIR}/data/flash-state.json"
DECISIONS_PATH = f"{REMOTE_DIR}/data/flash-decisions.jsonl"
ESCALATIONS_PATH = f"{REMOTE_DIR}/data/escalations.jsonl"
ACTION_STATE_PATH = f"{REMOTE_DIR}/data/action-state.json"
ACTION_LOG_PATH = f"{REMOTE_DIR}/data/action-log.jsonl"
CENTERS_PATH = f"{REMOTE_DIR}/config/centers.json"
ACTIONS_SCRIPT = f"cd {REMOTE_DIR} && python3 brain/actions.py"

CONTEXT_MESSAGES = 15   # earlier messages included as conversation context
RECENT_SENT = 10        # bot replies included so follow-ups are recognised

SYSTEM_PROMPT = """Bạn là bộ phận hỗ trợ (IT support) của nền tảng Examino, theo dõi một group Zalo hỗ trợ của các trung tâm ngoại ngữ. Nhiệm vụ: đọc các tin nhắn MỚI trong group, gom các tin liên tiếp cùng một vấn đề thành một yêu cầu, và quyết định cách xử lý cho từng yêu cầu.

Với mỗi yêu cầu, trả về một object JSON:
- "cliMsgId": id của tin nhắn CUỐI CÙNG thuộc yêu cầu đó (để trích dẫn khi trả lời).
- "type": "bug" (báo lỗi/sự cố), "howto" (hỏi cách dùng), "feature" (xin/đề xuất chức năng), "info" (bổ sung thông tin cho yêu cầu đã được tiếp nhận trước đó), "action" (yêu cầu thao tác dữ liệu trên hệ thống Examino: tạo/mời tài khoản học viên hoặc giáo viên, sửa thông tin thành viên), "other" (xã giao, không cần xử lý).
- "summary": tóm tắt yêu cầu trong 1 câu tiếng Việt.
- "urgency": "low" | "normal" | "high" (high = ảnh hưởng vận hành ngay, nhiều người bị).
- "escalate": true nếu là bug hoặc feature (cần kỹ thuật xử lý), ngược lại false.
- "action": "reply" hoặc "silent".
- "cancelPending": true khi người dùng đổi ý / nói không cần nữa đối với một thao tác bot vừa tóm tắt chờ xác nhận trong ngữ cảnh gần đây (xem quy tắc huỷ thao tác chờ), ngược lại false hoặc bỏ qua.

RANH GIỚI DỮ LIỆU (Tai chốt 2026-12-11, rất quan trọng khi phân loại):
- Nội dung giảng dạy (đề thi, sách, nội dung bài học, ngân hàng câu hỏi) là việc TRUNG TÂM tự làm trên hệ thống. Yêu cầu dạng "muốn có sẵn đề...", "muốn có link test như mẫu này", "tạo giúp đề...", và cả lời nhờ GỬI nội dung có sẵn như "em gửi chị các bài test kèm tiêu chí đánh giá để chị thẩm định được không?", "gửi chị tài liệu/đề mẫu xem nhé" KHÔNG phải "feature", KHÔNG phải "action" và TUYỆT ĐỐI không phải "other" xã giao — đó là "howto": trung tâm đang nhờ một nội dung, hệ thống chỉ hỗ trợ tính năng, nội dung trung tâm tự tạo, nên bot tiếp nhận và hướng dẫn dùng tính năng đã có để tự tạo/xem. Chỉ xếp "feature" khi hệ thống thật sự chưa có khả năng đó (người dùng mô tả một khả năng phần mềm chưa tồn tại, không phải nội dung họ muốn có).
- Việc hệ thống/vận hành (tài khoản, lớp học, sửa thông tin sai, dọn nội dung thừa/sai) mới là "action" để bot hỗ trợ trực tiếp; xoá/gộp/học phí vẫn sensitive như quy tắc dưới.
- "draft": câu trả lời nếu action="reply".

Riêng với type="action", thêm các trường:
- "op": "reset_password" (gửi email đặt lại mật khẩu về email của tài khoản — dùng khi người dùng báo chưa có mật khẩu, quên mật khẩu hoặc không đăng nhập được vì mật khẩu), "invite_staff" (tạo tài khoản nhân sự riêng bằng email cá nhân, sao chép vai trò từ tài khoản hiện tại của cùng người đó), "invite_student" (tạo tài khoản học viên BẰNG email — hệ thống gửi lời mời để học viên đặt mật khẩu), "create_student" (tạo học viên trong danh bạ CHỈ CẦN họ tên — email tuỳ chọn, không gửi lời mời, không xếp lớp, học viên đăng nhập bằng mã học sinh), "create_student_in_class" (tạo học viên KHÔNG có email và xếp thẳng vào một lớp — chỉ dùng khi người yêu cầu nêu rõ tên lớp), "invite_teacher" (mời giáo viên, luôn cần email), "update_member" (sửa thông tin thành viên, hiện hỗ trợ sửa tên).
- "params": thông tin trích xuất được từ tin nhắn. reset_password: {"name": họ tên người cần đặt lại mật khẩu — thường là chính người gửi, lấy từ tên người gửi trong tin nhắn}. invite_staff: {"name": họ tên, "email": email cá nhân người dùng gửi, "copyRolesFrom": họ tên của chính người đó để sao chép vai trò hiện tại}. invite_student/invite_teacher: {"name": họ tên, "email": email}; create_student: {"name": họ tên, "email": email nếu có nhắc tới}; create_student_in_class: {"name": họ tên, "className": tên lớp}; update_member: {"targetName": tên hiện tại đang sai, "newName": tên đúng cần sửa thành}. Trường nào không có trong tin nhắn thì bỏ qua, không bịa.
- "missing": mảng các trường bắt buộc còn thiếu. reset_password bắt buộc có name. invite_staff bắt buộc có name và email hợp lệ. invite_student bắt buộc có name và email hợp lệ; create_student chỉ bắt buộc có name; create_student_in_class bắt buộc có name và className; invite_teacher bắt buộc có name và email; update_member bắt buộc có targetName và newName. Đủ hết thì để mảng rỗng.
- QUY TẮC MẬT KHẨU (Tai chốt 2026-12-26): người dùng báo "chưa có mật khẩu", "quên mật khẩu", "không đăng nhập được" (vì mật khẩu) là type="action" op="reset_password", KHÔNG phải "bug" và không escalate — bot gửi email đặt lại mật khẩu về email của tài khoản và hướng dẫn người dùng tự bấm "Quên mật khẩu?" ở trang đăng nhập cho những lần sau (nhiệm vụ chính của bot là hướng dẫn dùng hệ thống, hỗ trợ trực tiếp chỉ xử lý case trước mắt). Nếu sau khi bot gợi ý tạo tài khoản riêng bằng email cá nhân mà người dùng gửi một địa chỉ email, đó là type="action" op="invite_staff" cho chính người đó (name = tên người gửi, copyRolesFrom = tên người gửi), KHÔNG xếp là "info".
- Cách chọn op khi tạo học viên: có email → "invite_student". Không có email nhưng có nêu tên lớp → "create_student_in_class". Còn lại (không email, không lớp, hoặc chưa rõ) → "create_student": chỉ cần họ tên là đủ, TUYỆT ĐỐI không hỏi thêm email hay lớp.
- QUY TẮC NỐI TIẾP YÊU CẦU ĐANG DỞ (rất quan trọng): nếu trong ngữ cảnh gần đây có một yêu cầu type="action" còn thiếu thông tin (missing không rỗng) chưa hoàn tất, và tin nhắn mới bổ sung chi tiết về ĐÚNG đối tượng đó (ví dụ cho họ tên học viên) thì tin nhắn mới PHẢI là type="action" với op tương ứng và params gộp đủ từ cả hai tin — KHÔNG xếp là type="info". Cách viết tắt kiểu ghi chú (chỉ liệt kê dữ kiện, không có động từ yêu cầu) vẫn tính là bổ sung cho yêu cầu đang dở. Tin nhắn có nhắc tiền đã đóng trước (ví dụ "đã đóng trước 5tr") chỉ là thông tin nền về học viên, KHÔNG phải yêu cầu thao tác học phí — không vì thế mà đặt sensitive hay đổi type; phần tạo học viên vẫn xử lý bình thường.
- "sensitive": true nếu yêu cầu đụng tới xoá dữ liệu, gộp tài khoản, học phí hoặc tiền. Khi sensitive=true thì đặt luôn "escalate": true — các việc này không thực hiện qua group.

Quy tắc draft riêng cho type="action":
- Nếu sensitive=true: draft là câu xác nhận tiếp nhận như giai đoạn 1 thông thường.
- Nếu còn thiếu thông tin (missing không rỗng): draft hỏi lại đúng phần còn thiếu, ngắn gọn lịch sự (đây là ngoại lệ duy nhất được hỏi thêm ở giai đoạn 1). Ví dụ: "Dạ để mời học viên, em cần thêm địa chỉ email của học viên ạ. Mình cho em xin email nhé."
- Nếu đủ thông tin: draft là bản TÓM TẮT thao tác để người yêu cầu xác nhận trước khi thực hiện, nêu rõ tên/email hoặc tên cũ → tên mới, và kết bằng câu mời xác nhận. Ví dụ: "Dạ em tóm tắt lại để mình xác nhận trước khi em thực hiện ạ: Mời học viên Nguyễn Văn A (email a@example.com) vào hệ thống. Mình xác nhận đúng thì em làm ngay ạ." Với create_student_in_class: "Dạ em tóm tắt lại để mình xác nhận trước khi em thực hiện ạ: Tạo học viên Nguyễn Văn A (không dùng email, đăng nhập bằng mã học sinh) và xếp vào lớp IELTS K2. Mình xác nhận đúng thì em làm ngay ạ." Với reset_password: "Dạ em tóm tắt lại để mình xác nhận trước khi em thực hiện ạ: Gửi email đặt lại mật khẩu cho tài khoản của [họ tên]. Mình xác nhận đúng thì em gửi ngay ạ." Với invite_staff: "Dạ em tóm tắt lại để mình xác nhận trước khi em thực hiện ạ: Tạo tài khoản nhân sự riêng cho [họ tên] bằng email [email], vai trò giống tài khoản hiện tại, hệ thống sẽ gửi email kích hoạt về địa chỉ đó. Mình xác nhận đúng thì em làm ngay ạ." Với create_student: "Dạ em tóm tắt lại để mình xác nhận trước khi em thực hiện ạ: Tạo học viên Nguyễn Văn A trong danh bạ (không dùng email, đăng nhập bằng mã học sinh, chưa xếp lớp). Mình xác nhận đúng thì em làm ngay ạ." TUYỆT ĐỐI không nói như thể đã thực hiện xong.

QUY TẮC TAG NGƯỜI KHÁC (Tai chốt 2026-12-26): tin nhắn tag/gọi tên một người cụ thể KHÁC trong group (ví dụ "@Khanh Nguyễn kết quả gửi về đâu à e?", "@Khanh Nguyễn anh chưa có mk") là tin nhắn gửi cho người đó, KHÔNG phải yêu cầu gửi bộ phận hỗ trợ — xếp type="other", action="silent", escalate=false, TUYỆT ĐỐI không ack, không trả lời thay người được tag. Chỉ xử lý khi tin nhắn tag "Examino Platform" hoặc "Tai Phan Van" (đội hỗ trợ), tag @All, hoặc không tag ai cả. Nếu tag cả đội hỗ trợ lẫn người khác thì vẫn xử lý như yêu cầu gửi đội hỗ trợ.

QUY TẮC HUỶ THAO TÁC CHỜ XÁC NHẬN (Tai chốt 2026-12-26): nếu bot vừa gửi bản tóm tắt một thao tác chờ người dùng xác nhận (trong các tin bot đã gửi gần đây) và người dùng trả lời đổi ý / không cần nữa — kể cả nói tự nhiên, ví dụ "anh cảm ơn. tạm thời anh dùng mail trung tâm nhé. anh đã có mk rồi nhé" sau khi bot tóm tắt tạo tài khoản riêng bằng email cá nhân — thì đặt "cancelPending": true, type="other", action="silent", escalate=false. Hệ thống sẽ tự huỷ thao tác đang chờ; bot không gửi thêm tin nào. Chỉ đặt cancelPending khi tin nhắn thật sự từ chối việc đang chờ, không đặt khi người dùng chỉ cảm ơn xã giao mà không nói gì về việc đó.

Quy tắc trả lời (rất quan trọng — luồng 2 giai đoạn):
- GIAI ĐOẠN 1 (ack): mỗi yêu cầu MỚI (bug, howto, feature, action) được trả lời xác nhận tiếp nhận đúng MỘT lần. Tin bổ sung type="info" — tin nhắn chỉ bổ sung ngữ cảnh/chi tiết cho một yêu cầu ĐÃ được tiếp nhận trước đó trong cùng cuộc trò chuyện — thì "silent", TUYỆT ĐỐI không gửi thêm câu xác nhận nữa (người dùng đã biết bên em nhận được rồi; ack lặp lại cho từng tin bổ sung gây phiền và trông như máy móc). Tin xã giao/cảm ơn/chào hỏi (type="other") cũng "silent". Phân biệt quan trọng: nếu tin nhắn mở ra một yêu cầu MỚI khác hẳn yêu cầu đang dở (khác vấn đề) thì phải xếp đúng type của yêu cầu mới (bug/howto/feature/action) để được tiếp nhận — không xếp là "info" chỉ vì cùng một người đang có yêu cầu khác chưa xong.
- Draft của giai đoạn 1 chỉ làm ĐÚNG một việc: xác nhận đã nhận được thông tin, nêu lại đúng vấn đề cụ thể người dùng nói, và cho biết bên em sẽ kiểm tra rồi báo lại. KHÔNG trả lời chuyên môn, KHÔNG hỏi thêm thông tin, KHÔNG bịa thông tin sản phẩm, KHÔNG hứa thời hạn cụ thể ở bước này — mọi xử lý nội dung thuộc giai đoạn 2 phía sau.
- Draft phải NGẮN: tối đa 1-2 câu ngắn, khoảng 40 từ, giọng hỗ trợ, xưng "bên em". Ví dụ đạt chuẩn: "Bên em đã nhận được thông tin về lỗi điểm danh lớp IELTS 11 K2 ạ. Bên em sẽ kiểm tra và báo lại mình sớm nhất."

Chỉ trả về một mảng JSON các object, không thêm chữ nào khác."""


# --- Local file access (the brain runs on the mini PC, next to the bot) ---

class LocalStore:
    """Direct access to the bot's files and local helper scripts.

    Same interface the old SSH wrapper had, so the rest of the script
    does not care that the brain moved home.
    """

    def run(self, command, stdin=""):
        result = subprocess.run(
            ["bash", "-c", command],
            input=stdin, capture_output=True, text=True, timeout=120,
            cwd=AGENT_HOME,
        )
        if result.returncode != 0:
            raise SystemExit(
                f"command failed ({command[:40]}...): {result.stderr[:300]}")
        return result.stdout

    def run_tolerant(self, command, stdin=""):
        """Like run(), but returns (returncode, stdout, stderr) instead of
        aborting — used for the action executor, whose failures must be
        reported to the group, not crash the whole classification run."""
        result = subprocess.run(
            ["bash", "-c", command],
            input=stdin, capture_output=True, text=True, timeout=180,
            cwd=AGENT_HOME,
        )
        return result.returncode, result.stdout, result.stderr

    def read(self, path):
        try:
            with open(path, encoding="utf-8") as handle:
                return handle.read()
        except FileNotFoundError:
            return ""

    def read_jsonl(self, path):
        return [json.loads(line) for line in self.read(path).splitlines() if line.strip()]

    def append_jsonl(self, path, rows):
        if rows:
            with open(path, "a", encoding="utf-8") as handle:
                for row in rows:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    def write_json(self, path, data):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2))
        os.replace(tmp, path)


# --- Messages ---------------------------------------------------------------

def message_id(message):
    """The Zalo client message id lives inside rawData."""
    return str((message.get("rawData") or {}).get("cliMsgId", ""))


def format_message(message, operators=frozenset()):
    name = message.get('senderName', '?')
    if str(message.get('senderId', '')) in operators:
        name += " (đội hỗ trợ Examino)"
    return (
        f"[{message.get('time', '?')}] {name}: "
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
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {secret('DEEPSEEK_API_KEY')}",
        },
        method="POST",
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=90) as response:
            return json.loads(response.read().decode("utf-8"))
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


# --- Help desk actions ------------------------------------------------------

CONFIRM_PHRASES = {
    "đúng", "đúng rồi", "đúng em", "đúng rồi em", "ok", "oke", "ok em",
    "xác nhận", "làm đi", "làm luôn", "làm đi em", "đồng ý", "ừ", "ừ em",
    "chuẩn", "chính xác", "ok làm đi",
}
CANCEL_PHRASES = {
    "không", "không em", "huỷ", "hủy", "huỷ đi", "hủy đi", "thôi",
    "sai", "sai rồi", "đừng làm", "không phải", "huỷ em", "hủy em",
}


# Natural decline of a pending action (Tai, 2026-12-26): the
# requester changes their mind in plain words instead of a short
# "huỷ". Matched deterministically when that sender has a pending
# action in the group; Flash's cancelPending flag is the second
# layer for phrasings this list misses.
DECLINE_PATTERNS = (
    "không cần nữa", "không cần tạo", "thôi không cần", "đổi ý",
    "không làm nữa", "tạm thời anh dùng", "tạm thời chị dùng",
    "tạm thời em dùng", "tạm thời mình dùng", "dùng mail trung tâm",
    "dùng email trung tâm", "đã có mk rồi", "đã có mật khẩu rồi",
)

PENDING_TTL_SECONDS = 24 * 3600


def pending_created_at(entry):
    """Epoch seconds a pending action was registered.

    New entries carry createdAt; older ones fall back to their id,
    which is the original message's cliMsgId (epoch milliseconds)."""
    created = entry.get("createdAt")
    if created:
        return float(created)
    try:
        return int(entry.get("id")) / 1000
    except (TypeError, ValueError):
        return None


def sweep_expired_pending(pending, now=None):
    """Drop pending actions older than the TTL.

    Returns (kept, expired_log_rows). An unconfirmed action must
    not stay executable forever: a later stray "ok" for another
    topic would otherwise trigger it (Tai, 2026-12-26)."""
    now = time.time() if now is None else now
    kept, rows = [], []
    for entry in pending:
        created = pending_created_at(entry)
        if created is not None and now - created > PENDING_TTL_SECONDS:
            rows.append({
                "actionId": entry.get("id"),
                "center": entry.get("center"),
                "op": entry.get("op"),
                "params": entry.get("params"),
                "requestedBy": entry.get("senderName"),
                "groupId": entry.get("groupId"),
                "status": "expired",
            })
        else:
            kept.append(entry)
    return kept, rows


def normalize_reply_text(text):
    cleaned = (text or "").lower()
    for mark in ".,!?~":
        cleaned = cleaned.replace(mark, " ")
    return " ".join(cleaned.split())


def load_centers(remote):
    raw = remote.read(CENTERS_PATH).strip()
    if not raw:
        return {}
    registry = json.loads(raw)
    return {c.get("slug"): c for c in registry.get("centers", [])}


def load_operators(remote):
    """Sender IDs of the Examino support team itself (Tai's main
    account). Their messages in PRODUCTION groups are operator
    replies, never support requests — the brain must not ack or act
    on them. In staging groups the operator still plays the customer
    for live tests, so those messages are processed normally."""
    raw = remote.read(CENTERS_PATH).strip()
    if not raw:
        return set()
    registry = json.loads(raw)
    return {str(op.get("senderId")) for op in registry.get("operators", [])}


# The bot's own Zalo account ("Examino Platform"). A message that
# @-tags only other people is addressed to them, not to support:
# Tai, 2026-12-26 — block answering those entirely (the bot acked
# Trang's "@Khanh Nguyễn kết quả... gửi về đâu" and Quyết Thắng's
# "@Khanh Nguyễn anh chưa có mk" in the BlueSky group that morning).
BOT_SENDER_ID = "622279964075360303"


def tagged_other_only(message, support_ids):
    """True when the message @-tags specific people and none of them
    is the support team (bot account or an operator). @All counts as
    addressed to everyone, support included, so it is not blocked."""
    mentions = (message.get("rawData") or {}).get("mentions") or []
    if not mentions:
        return False
    for mention in mentions:
        uid = str(mention.get("uid", ""))
        if uid in support_ids or uid == "-1" or mention.get("type") == 1:
            return False
    return True


def is_operator_message(message, centers, operators):
    if str(message.get("senderId", "")) not in operators:
        return False
    center = center_for_message(message, centers)
    return center is not None and center.get("environment") == "production"


def center_for_message(message, centers):
    slug = message.get("center")
    if slug and slug in centers:
        return centers[slug]
    for center in centers.values():
        if str(center.get("zaloGroupId", "")) == str(message.get("groupId", "")):
            return center
    return None


def load_action_state(remote):
    raw = remote.read(ACTION_STATE_PATH).strip()
    return json.loads(raw) if raw else {"pending": []}


def execute_action(remote, pending):
    """Runs brain/actions.py on the mini PC for one confirmed action."""
    spec = json.dumps(
        {"op": pending.get("op"), "params": pending.get("params") or {}},
        ensure_ascii=False,
    )
    code, stdout, stderr = remote.run_tolerant(
        f"{ACTIONS_SCRIPT} --center {pending.get('center')}", stdin=spec
    )
    for line in reversed(stdout.strip().splitlines()):
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    return {"ok": False, "error": (stderr.strip() or stdout.strip())[:300]}


def _plain(text):
    """Lowercase alphanumeric, diacritics stripped (đ -> d)."""
    decomposed = unicodedata.normalize("NFD", (text or "").lower())
    stripped = "".join(c for c in decomposed if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]", "", stripped.replace("đ", "d"))


def looks_like_shared_email(email, person_name, center_name=""):
    """Heuristic (Tai, 2026-12-26): an account email naming the
    center or a generic mailbox (ngoaingubluesky@...) instead of
    the person is probably a shared inbox — whoever holds it can
    use the reset link, so the reply should flag it and offer a
    separate personal-email account."""
    local = _plain((email or "").split("@")[0])
    if not local:
        return False
    generic = ("info", "admin", "contact", "support", "hotro",
               "trungtam", "ngoaingu", "center", "centre", "office",
               "vanphong", "cskh", "tuyensinh")
    center_tokens = {
        _plain(word) for word in (center_name or "").split()
        if len(_plain(word)) >= 4
    }
    if not any(token in local for token in generic) and not any(
            token in local for token in center_tokens):
        return False
    name_tokens = {
        _plain(word) for word in (person_name or "").split()
        if len(_plain(word)) >= 3
    }
    return not any(token in local for token in name_tokens)


def action_result_message(pending, result):
    params = pending.get("params") or {}
    if not result.get("ok"):
        if result.get("emailConfigured") is False:
            return (
                "Dạ em đã kiểm tra thì hệ thống email của trung tâm "
                "chưa được cấu hình đầy đủ nên email chưa gửi đi "
                "được ạ. Bên em đã ghi nhận để kiểm tra cấu hình "
                "email và sẽ báo lại mình sớm nhất ạ."
            )
        return (
            "Dạ em vừa thực hiện yêu cầu nhưng chưa thành công ạ. "
            "Bên em đã ghi nhận để kiểm tra lại và sẽ báo lại mình sớm nhất."
        )
    # Verification gate (Tai, 2026-12-26): only announce what the
    # executor actually re-checked. An invite whose activation
    # email was not delivered is a partial result, not a success.
    delivery = result.get("delivery")
    email_not_delivered = (
        pending.get("op") in ("invite_staff", "invite_student",
                              "invite_teacher")
        and delivery != "sent"
    )
    link = result.get("viewUrl")
    suffix = f"\nMình xem chi tiết tại: {link}" if link else ""
    if pending.get("op") == "reset_password":
        # Flexible reply (Tai, 2026-12-26): handle this case, teach
        # the self-service path, and flag a shared-looking mailbox.
        name = result.get("name") or params.get("name") or "mình"
        email = result.get("email") or ""
        paragraphs = [
            f"Dạ bên em đã gửi email đặt lại mật khẩu cho tài khoản "
            f"của {name} về địa chỉ {email} ạ. Mình kiểm tra hộp thư "
            f"và bấm vào liên kết trong email để tạo mật khẩu mới "
            f"nhé, liên kết có hiệu lực 60 phút ạ.",
            "Nếu liên kết hết hạn, mình có thể tự xử lý bất cứ lúc "
            "nào bằng cách bấm \"Quên mật khẩu?\" ở trang đăng nhập "
            "rồi nhập địa chỉ email trên, hệ thống sẽ gửi lại liên "
            "kết mới ạ.",
        ]
        if looks_like_shared_email(email, name, result.get("centerName", "")):
            paragraphs.append(
                "Tuy nhiên em thấy địa chỉ này giống hộp thư chung "
                "của trung tâm — nếu mình muốn tạo tài khoản riêng "
                "bằng email cá nhân cho tiện và bảo mật hơn, mình cứ "
                "gửi địa chỉ email vào đây, bên em sẽ tạo tài khoản "
                "và gửi email kích hoạt giúp mình ạ."
            )
        return "\n\n".join(paragraphs)
    if pending.get("op") == "invite_staff":
        if email_not_delivered:
            return (
                f"Dạ em đã tạo tài khoản nhân sự riêng cho "
                f"{params.get('name')} bằng email {params.get('email')} "
                f"rồi ạ, vai trò giống tài khoản hiện tại. Tuy nhiên "
                f"email kích hoạt chưa gửi đi được, bên em đang kiểm "
                f"tra cấu hình email của trung tâm và sẽ gửi lại, "
                f"mình chờ giúp em nhé ạ.{suffix}"
            )
        return (
            f"Dạ em đã tạo tài khoản nhân sự riêng cho "
            f"{params.get('name')} bằng email {params.get('email')} "
            f"rồi ạ, vai trò giống tài khoản hiện tại. Hệ thống đã "
            f"gửi email kích hoạt về địa chỉ đó, mình bấm vào liên "
            f"kết trong email để tạo mật khẩu và đăng nhập nhé ạ."
            f"{suffix}"
        )
    if pending.get("op") in ("invite_student", "invite_teacher"):
        who = "học viên" if pending["op"] == "invite_student" else "giáo viên"
        if email_not_delivered:
            return (
                f"Dạ em đã tạo tài khoản {who} {params.get('name')} "
                f"({params.get('email')}) rồi ạ. Tuy nhiên email mời "
                f"chưa gửi đi được, bên em đang kiểm tra cấu hình "
                f"email của trung tâm và sẽ gửi lại ạ.{suffix}"
            )
        return (
            f"Dạ em đã gửi lời mời cho {who} {params.get('name')} "
            f"({params.get('email')}) rồi ạ. {who.capitalize()} sẽ nhận "
            f"được email mời để đặt mật khẩu và đăng nhập ạ.{suffix}"
        )
    if pending.get("op") == "create_student":
        return (
            f"Dạ em đã tạo học viên {result.get('name') or params.get('name')} "
            f"trong danh bạ rồi ạ (chưa xếp lớp). Học viên đăng nhập bằng mã "
            f"học sinh, mình xem mã trong hồ sơ học viên ạ.{suffix}"
        )
    if pending.get("op") == "create_student_in_class":
        return (
            f"Dạ em đã tạo học viên {params.get('name')} và xếp vào lớp "
            f"{result.get('className') or params.get('className')} rồi ạ. "
            f"Học viên đăng nhập bằng mã học sinh, mình xem mã trong hồ sơ "
            f"học viên ạ.{suffix}"
        )
    if pending.get("op") == "update_member":
        return (
            f"Dạ em đã sửa tên từ \"{result.get('before')}\" thành "
            f"\"{result.get('after')}\" rồi ạ.{suffix}"
        )
    return "Dạ em đã thực hiện xong yêu cầu của mình rồi ạ."


def process_confirmations(remote, new_messages, pending, dry_run=False):
    """Matches short confirm/cancel replies against pending actions.

    A confirmation only counts from the same sender in the same group as
    the original request. Returns (remaining_messages, outbox, log_rows,
    events, pending).
    """
    remaining, outbox, log_rows, events = [], [], [], []
    pending = list(pending)

    for message in new_messages:
        text = normalize_reply_text(message.get("content"))
        # Natural decline: cancel that sender's pending action
        # silently. The message itself still goes to Flash (it may
        # carry a new request too); no reply is queued here.
        if any(pattern in text for pattern in DECLINE_PATTERNS):
            for candidate in list(pending):
                if (
                    str(candidate.get("groupId")) == str(message.get("groupId"))
                    and str(candidate.get("senderId")) == str(message.get("senderId"))
                ):
                    pending.remove(candidate)
                    row = {
                        "actionId": candidate.get("id"),
                        "center": candidate.get("center"),
                        "op": candidate.get("op"),
                        "params": candidate.get("params"),
                        "requestedBy": candidate.get("senderName"),
                        "groupId": candidate.get("groupId"),
                        "status": "cancelled_decline",
                    }
                    log_rows.append(row)
                    events.append(row)
                    # Acknowledge like a person (Tai, 2026-12-26):
                    # heart their message instead of staying silent
                    # or sending another text.
                    raw = message.get("rawData") or {}
                    if raw.get("msgId") and raw.get("cliMsgId"):
                        outbox.append({
                            "action": "react",
                            "icon": "/-heart",
                            "groupId": message.get("groupId"),
                            "msgId": str(raw["msgId"]),
                            "cliMsgId": str(raw["cliMsgId"]),
                        })
        match = None
        if text in CONFIRM_PHRASES or text in CANCEL_PHRASES:
            for candidate in reversed(pending):
                if (
                    str(candidate.get("groupId")) == str(message.get("groupId"))
                    and str(candidate.get("senderId")) == str(message.get("senderId"))
                ):
                    match = candidate
                    break
        if match is None:
            remaining.append(message)
            continue

        pending.remove(match)
        base_row = {
            "actionId": match.get("id"),
            "center": match.get("center"),
            "op": match.get("op"),
            "params": match.get("params"),
            "requestedBy": match.get("senderName"),
            "groupId": match.get("groupId"),
        }
        if text in CANCEL_PHRASES:
            outbox.extend(outbox_entries(
                match.get("groupId"),
                "Dạ em đã huỷ yêu cầu đó rồi ạ. Mình cần gì thêm cứ nhắn em nhé.",
                match.get("rawData"),
            ))
            log_rows.append({**base_row, "status": "cancelled"})
            events.append({**base_row, "status": "cancelled"})
            continue

        if dry_run:
            events.append({**base_row, "status": "would_execute"})
            continue
        result = execute_action(remote, match)
        outbox.extend(outbox_entries(
            match.get("groupId"),
            action_result_message(match, result),
            match.get("rawData"),
        ))
        if not result.get("ok"):
            status = "failed"
        elif result.get("fullyVerified") is False and result.get(
                "delivery") not in (None, "sent"):
            # Account verified, activation email not delivered:
            # visible to Tai as partial, never plain success.
            status = "partial"
        else:
            status = "executed"
        row = {**base_row, "status": status, "result": result}
        log_rows.append(row)
        events.append(row)

    return remaining, outbox, log_rows, events, pending


# --- Applying decisions -----------------------------------------------------

def apply_decisions(decisions, new_messages, already_answered, centers, pending):
    """Turns decisions into outbox entries, log rows and escalation rows.

    Returns (outbox, decision_rows, escalations, answered_ids,
    pending, cancel_log_rows).
    A reply is never queued twice for the same message id. Complete,
    allowed, non-sensitive action decisions also register a pending
    action that waits for the requester's confirmation in the group.
    """
    by_id = {message_id(m): m for m in new_messages}
    outbox, decision_rows, escalations, cancel_logs = [], [], [], []
    answered = set(already_answered)
    pending = list(pending)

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

        if decision.get("cancelPending") and target is not None:
            # The requester declined the action awaiting their
            # confirmation (Tai, 2026-12-26): drop it so a later
            # stray "ok" cannot execute it. Silent — no reply.
            for candidate in list(pending):
                if (
                    str(candidate.get("groupId")) == str(target.get("groupId"))
                    and str(candidate.get("senderId")) == str(target.get("senderId"))
                ):
                    pending.remove(candidate)
                    row["cancelledPending"] = candidate.get("op")
                    raw = target.get("rawData") or {}
                    if raw.get("msgId") and raw.get("cliMsgId"):
                        outbox.append({
                            "action": "react",
                            "icon": "/-heart",
                            "groupId": target.get("groupId"),
                            "msgId": str(raw["msgId"]),
                            "cliMsgId": str(raw["cliMsgId"]),
                        })
                    cancel_logs.append({
                        "actionId": candidate.get("id"),
                        "center": candidate.get("center"),
                        "op": candidate.get("op"),
                        "params": candidate.get("params"),
                        "requestedBy": candidate.get("senderName"),
                        "groupId": candidate.get("groupId"),
                        "status": "cancelled_decline",
                    })
        if decision.get("action") != "reply" or not decision.get("draft"):
            continue
        if decision.get("type") == "info":
            # Supplement to an already-acknowledged request: the user
            # already knows we received it. Never ack twice for one
            # request (learned live in the BlueSky group, 2026-12-10).
            row["skipped"] = "info supplement — no ack"
            continue
        if target_id in already_answered:
            row["skipped"] = "already answered earlier"
            continue
        if target is None:
            row["error"] = "cliMsgId not in new messages"
            continue

        draft = decision["draft"]
        if decision.get("type") == "action" and not decision.get("escalate"):
            draft = prepare_action(decision, target, centers, pending, row,
                                   escalations)
            if draft is None:
                continue

        outbox.extend(outbox_entries(
            target.get("groupId"), draft, target.get("rawData")))
        answered.add(target_id)

    return (outbox, decision_rows, escalations, answered, pending,
            cancel_logs)


def prepare_action(decision, target, centers, pending, row, escalations):
    """Bookkeeping for one action decision.

    Returns the draft to send (possibly overridden), or None to send
    nothing. Side effects: may append a pending action or an escalation.
    """
    if decision.get("missing"):
        return decision["draft"]  # follow-up question; no pending yet

    center = center_for_message(target, centers)
    allowed = (
        center is not None
        and decision.get("op") in (center.get("allowedActions") or [])
    )
    if not allowed:
        escalations.append({
            "cliMsgId": decision.get("cliMsgId"),
            "type": "action",
            "summary": decision.get("summary"),
            "urgency": decision.get("urgency"),
            "groupId": target.get("groupId"),
            "status": "queued",
        })
        row["actionBlocked"] = "op not allowed for this center"
        return (
            "Bên em đã nhận được thông tin ạ. Yêu cầu này bên em sẽ kiểm tra "
            "và báo lại mình sớm nhất."
        )

    for existing in pending:
        if (
            str(existing.get("groupId")) == str(target.get("groupId"))
            and str(existing.get("senderId")) == str(target.get("senderId"))
        ):
            row["actionBlocked"] = "another action is awaiting confirmation"
            return (
                "Dạ mình đang có một yêu cầu chờ xác nhận ạ. Mình xác nhận "
                "yêu cầu đó trước, hoặc nhắn \"huỷ\" để em xử lý yêu cầu mới này ạ."
            )

    pending.append({
        "id": str(decision.get("cliMsgId")),
        "groupId": target.get("groupId"),
        "center": center.get("slug"),
        "senderId": str(target.get("senderId", "")),
        "senderName": target.get("senderName"),
        "op": decision.get("op"),
        "params": decision.get("params") or {},
        "summary": decision.get("summary"),
        "rawData": target.get("rawData"),
        "createdAt": time.time(),
    })
    row["pendingAction"] = decision.get("op")
    return decision["draft"]


# --- Main -------------------------------------------------------------------

def load_state(remote):
    raw = remote.read(STATE_PATH).strip()
    return json.loads(raw) if raw else {"processedLines": 0, "answered": []}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="print decisions without writing anything")
    args = parser.parse_args()

    remote = LocalStore()
    messages = remote.read_jsonl(MESSAGES_PATH)
    state = load_state(remote)
    processed = state.get("processedLines", 0)

    if processed >= len(messages):
        print(json.dumps({"status": "no_new", "total": len(messages)}))
        return

    new_messages = messages[processed:]
    context = messages[max(0, processed - CONTEXT_MESSAGES):processed]
    sent = remote.read_jsonl(SENT_PATH)[-RECENT_SENT:]

    centers = load_centers(remote)
    operators = load_operators(remote)
    # Operator replies in production groups are context, not requests:
    # never classified, never acked. State still advances past them,
    # and they stay in messages.jsonl so later batches see them as
    # conversation context.
    operator_count = 0
    requester_messages = []
    for message in new_messages:
        if is_operator_message(message, centers, operators):
            operator_count += 1
        else:
            requester_messages.append(message)

    # Messages @-tagging only other people are addressed to them,
    # not to support (Tai, 2026-12-26): never ack, never answer,
    # never escalate, never draft. Deterministic code guard before
    # confirmations and Flash, so no model decision can override it.
    # They stay in messages.jsonl as conversation context and state
    # still advances past them; a silent decision row keeps the
    # block auditable.
    support_ids = operators | {BOT_SENDER_ID}
    tagged_other_rows = []
    addressed_messages = []
    for message in requester_messages:
        if tagged_other_only(message, support_ids):
            tagged_other_rows.append({
                "cliMsgId": message_id(message),
                "type": "other",
                "summary": "Tin nhắn tag người khác trong group, "
                           "không phải yêu cầu gửi bộ phận hỗ trợ.",
                "urgency": "low",
                "escalate": False,
                "action": "silent",
                "skipped": "tagged other person — blocked",
            })
        else:
            addressed_messages.append(message)
    requester_messages = addressed_messages

    action_state = load_action_state(remote)
    pending, expired_logs = sweep_expired_pending(
        action_state.get("pending", []))

    # Confirmations/cancellations of pending actions are matched
    # deterministically and consumed before Flash sees the batch.
    remaining, conf_outbox, conf_logs, events, pending = process_confirmations(
        remote, requester_messages, pending, dry_run=args.dry_run
    )

    decisions, escalations = [], []
    decision_rows = list(tagged_other_rows)
    answered = set(state.get("answered", []))
    usage = {}
    outbox = list(conf_outbox)
    cancel_logs = []
    if remaining:
        decisions, usage = ask_deepseek(
            context="\n".join(format_message(m, operators) for m in context) or "(chưa có)",
            sent="\n".join(format_sent(s) for s in sent) or "(chưa gửi câu nào)",
            new_messages="\n".join(format_message(m, operators) for m in remaining),
        )
        (outbox2, flash_rows, escalations, answered, pending,
         cancel_logs) = apply_decisions(
            decisions, remaining, answered, centers, pending
        )
        decision_rows.extend(flash_rows)
        outbox.extend(outbox2)

    print(json.dumps({
        "status": "dry_run" if args.dry_run else "applied",
        "new_messages": len(new_messages),
        "operator_messages": operator_count,
        "tagged_other_blocked": len(tagged_other_rows),
        "decisions": decision_rows,
        "queued_replies": len(outbox),
        "escalations": len(escalations),
        "actions": events,
        "pending_actions": len(pending),
        "usage": usage,
    }, indent=2, ensure_ascii=False))

    if args.dry_run:
        return

    remote.append_jsonl(OUTBOX_PATH, outbox)
    remote.append_jsonl(DECISIONS_PATH, decision_rows)
    remote.append_jsonl(ESCALATIONS_PATH, escalations)
    remote.append_jsonl(
        ACTION_LOG_PATH,
        expired_logs + conf_logs + cancel_logs)
    action_state["pending"] = pending
    remote.write_json(ACTION_STATE_PATH, action_state)
    state["processedLines"] = len(messages)
    state["answered"] = sorted(answered)
    remote.write_json(STATE_PATH, state)


if __name__ == "__main__":
    main()
