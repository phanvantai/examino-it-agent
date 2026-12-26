#!/usr/bin/env python3
"""Examino IT Agent — stage-2 brain ("báo lại"): grounded howto answers.

Stage 1 (classify.py) acknowledges every request immediately. This is
stage 2 for the howto branch: for each classified howto request that
has not been answered yet, it retrieves the relevant Examino product
documentation from the repo on the mini PC (via brain/retrieve.py,
which runs there), asks DeepSeek to draft a detailed answer grounded
ONLY in those doc sections, and records the draft for Tai's approval.

A draft is never posted automatically: Tai approves it in chat, then
`answer.py --post <cliMsgId>` queues the approved text into the bot's
outbox, quoting the original question. If the docs do not cover the
question, the draft is marked ungrounded and escalated to Tai instead
of inventing an answer.

State lives next to the bot's data on the mini PC:
  data/answer-state.json   {drafted: [cliMsgId], posted: [cliMsgId]}
  data/answer-drafts.jsonl one JSON object per drafted answer

Usage:
  answer.py [--dry-run]      draft answers for all pending howto items
  answer.py --post <id>      queue an approved draft into the outbox
"""
import argparse
import json
import math
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from messaging import outbox_entries  # noqa: E402

# --- Config ---------------------------------------------------------------

DEEPSEEK_HOST = "api.deepseek.com"
MODEL = "deepseek-flash"

GEMINI_HOST = "generativelanguage.googleapis.com"
EMBED_MODEL = "gemini-embedding-001"
EMBED_DIMS = 768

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
OUTBOX_PATH = f"{REMOTE_DIR}/data/outbox.jsonl"
DECISIONS_PATH = f"{REMOTE_DIR}/data/flash-decisions.jsonl"
ANSWER_STATE_PATH = f"{REMOTE_DIR}/data/answer-state.json"
DRAFTS_PATH = f"{REMOTE_DIR}/data/answer-drafts.jsonl"
RETRIEVE_CMD = f"python3 {REMOTE_DIR}/brain/retrieve.py"

SYSTEM_PROMPT = """Bạn là bộ phận hỗ trợ của nền tảng Examino, đang soạn câu trả lời CHI TIẾT (giai đoạn 2) cho một câu hỏi cách dùng của trung tâm ngoại ngữ trong group Zalo. Trước đó bên em đã xác nhận tiếp nhận; đây là lúc báo lại kết quả.

Bạn được cung cấp các ĐOẠN TÀI LIỆU sản phẩm Examino liên quan. Quy tắc bắt buộc:
- CHỈ dùng thông tin có trong tài liệu được cung cấp. Tài liệu không nói thì không tự suy diễn, không bịa tính năng, nút bấm hay quy trình.
- Nếu tài liệu không đủ để trả lời chắc chắn, trả về {"grounded": false, "missing": "<nêu ngắn gọn phần thông tin còn thiếu>"}.
- Nếu câu hỏi hỏi tính năng/đường link "đã có chưa" hay "có làm được không": tài liệu không biết trạng thái dữ liệu riêng của trung tâm, nên KHÔNG khẳng định trung tâm đã có sẵn hay chưa; thay vào đó giải thích cơ chế và các bước tạo/dùng tính năng đó theo tài liệu. Chỉ trả grounded=false khi chính cơ chế/cách làm cũng không có trong tài liệu.
- Nếu đủ, trả về {"grounded": true, "answer": "<câu trả lời>"}.

Cách viết câu trả lời (đăng thẳng vào group Zalo):
- Giọng hỗ trợ, xưng "bên em", gọi người hỏi là "mình".
- Mở đầu 1 câu ngắn xác nhận lại đúng vấn đề, rồi hướng dẫn theo từng bước đánh số 1. 2. 3. — mỗi bước là một thao tác cụ thể trên hệ thống (màn hình/tab nào, làm gì), dùng đúng thuật ngữ trong tài liệu.
- Kết bằng 1-2 lưu ý quan trọng nếu tài liệu có nêu (điều kiện, giới hạn, trường hợp đặc biệt).
- Văn bản thuần cho Zalo: KHÔNG markdown, không bảng, không in đậm. Khoảng 150-280 từ — đủ chi tiết để người đọc làm theo được ngay.
- KHÔNG hứa thời hạn, KHÔNG nhắc tới tài liệu nội bộ hay quá trình xử lý.

Chỉ trả về một object JSON, không thêm chữ nào khác."""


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


# --- DeepSeek ---------------------------------------------------------------

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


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
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=120) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", "replace")[:500]
        raise SystemExit(f"DeepSeek HTTP {error.code}: {body}") from error


def parse_json_reply(text):
    """DeepSeek sometimes wraps its JSON in a string, or in fences."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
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
    if not isinstance(parsed, dict):
        raise SystemExit(f"Unexpected DeepSeek output shape: {text[:300]}")
    return parsed


def ask_deepseek(question, chunks):
    """Draft one grounded answer. Returns (draft, usage).

    Same reasoning-model caveat as classify.py: deepseek-flash can
    spend the whole budget reasoning and return an empty reply, so one
    retry is built in.
    """
    context = "\n\n".join(
        f"--- Tài liệu: {c['source']} › {c['heading']}\n{c['text']}"
        for c in chunks
    ) or "(không tìm thấy đoạn tài liệu nào liên quan)"
    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": (
                f"CÂU HỎI CỦA TRUNG TÂM:\n{question}\n\n"
                f"TÀI LIỆU SẢN PHẨM LIÊN QUAN:\n{context}\n\n"
                "Trả về object JSON theo quy tắc đã nêu."
            )},
        ],
        "temperature": 0.2,
        "max_tokens": 6000,
        "response_format": {"type": "json_object"},
    }
    for attempt in (1, 2):
        result = call_deepseek(payload)
        text = result["choices"][0]["message"]["content"]
        if text and text.strip():
            return parse_json_reply(text), result.get("usage", {})
        if attempt == 2:
            raise SystemExit(
                "DeepSeek returned an empty reply twice. Usage: "
                f"{json.dumps(result.get('usage', {}))}"
            )


# --- Stage 2 ----------------------------------------------------------------

def message_id(message):
    return str((message.get("rawData") or {}).get("cliMsgId", ""))


def load_answer_state(remote):
    raw = remote.read(ANSWER_STATE_PATH).strip()
    return json.loads(raw) if raw else {"drafted": [], "posted": []}


def pending_howto(remote, state):
    """Classified howto requests that stage 2 has not drafted yet."""
    done = set(state.get("drafted", [])) | set(state.get("posted", []))
    messages = {message_id(m): m for m in remote.read_jsonl(MESSAGES_PATH)}
    pending = []
    for decision in remote.read_jsonl(DECISIONS_PATH):
        target_id = str(decision.get("cliMsgId"))
        if decision.get("type") != "howto" or decision.get("action") != "reply":
            continue
        if target_id in done or target_id not in messages:
            continue
        pending.append((decision, messages[target_id]))
    return pending


# --- Semantic retrieval (Gemini embeddings + cosine over the doc index) -----

def gemini_post(path, body):
    request = urllib.request.Request(
        f"https://{GEMINI_HOST}/v1beta/{path}",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": secret("GEMINI_API_KEY"),
        },
        method="POST",
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:500]
        # RuntimeError, not SystemExit: retrieve() catches it to fall
        # back to keyword search instead of killing the whole run.
        raise RuntimeError(f"Gemini HTTP {error.code}: {detail}") from error


def embed_query(text):
    """Embed one question as a normalized RETRIEVAL_QUERY vector."""
    result = gemini_post(f"models/{EMBED_MODEL}:embedContent", {
        "content": {"parts": [{"text": text}]},
        "taskType": "RETRIEVAL_QUERY",
        "outputDimensionality": EMBED_DIMS,
    })
    vector = result["embedding"]["values"]
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


def retrieve_semantic(remote, question):
    vector = embed_query(question)
    remote.run("cat > /tmp/query-vector.json",
               stdin=json.dumps({"vector": vector}))
    found = json.loads(remote.run(
        f"{RETRIEVE_CMD} --search-vector --vector-file /tmp/query-vector.json"
        " --top 12"))
    if not found.get("chunks"):
        raise RuntimeError("semantic search returned no chunks")
    return found


def rewrite_query(question):
    """Expand a colloquial support question into doc vocabulary.

    Center staff ask in everyday words ("có link test cho các cấp học
    chưa"); the docs speak feature language ("Quick Test", "Bài kiểm
    tra của lớp"). Embedding the raw question retrieves generic
    chunks — seen live 2026-12-10, when the right docs ranked
    11th-50th and the draft came back ungrounded. One small Flash
    call rewrites the question into search terms the documentation
    actually uses. Any failure falls back to the raw question:
    retrieval must never break on the rewrite step.
    """
    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": (
                "Bạn viết lại câu hỏi hỗ trợ về nền tảng Examino thành "
                "cụm từ tìm kiếm trong tài liệu sản phẩm. Giữ nguyên ý "
                "câu hỏi, bổ sung thuật ngữ tính năng mà tài liệu hay "
                "dùng (tiếng Việt và tiếng Anh, ví dụ: Quick Test, bài "
                "kiểm tra của lớp, đề thi, billing, sổ học phí, "
                "placement, Cambridge Starters Movers Flyers KET PET "
                "IELTS). Trả về object JSON: {\"query\": \"...\"}."
            )},
            {"role": "user", "content": question},
        ],
        "temperature": 0.2,
        "max_tokens": 2000,
        "response_format": {"type": "json_object"},
    }
    try:
        result = call_deepseek(payload)
        text = result["choices"][0]["message"]["content"]
        rewritten = parse_json_reply(text).get("query", "").strip()
        return rewritten or question
    except (Exception, SystemExit) as error:  # noqa: BLE001 — deliberate graceful fallback; parse_json_reply raises SystemExit on empty Flash replies
        print(f"query rewrite failed ({error}); using raw question",
              file=sys.stderr)
        return question


def rerank(question, candidates):
    """Flash re-scores candidate chunks for relevance to the question.

    Rank fusion still lets generic chunks outrank the one section
    that answers the question (the docs are written for developers,
    so vocabulary overlaps everywhere). A small model pass over the
    top candidates — source, heading and a text excerpt each — is
    far better at "does this section answer this question" than
    embedding distance. Any failure keeps the fusion order.
    """
    if len(candidates) <= 6:
        return candidates
    listing = "\n".join(
        f"{i}. {c['source']} › {c.get('heading')}: "
        f"{' '.join(c['text'].split())[:240]}"
        for i, c in enumerate(candidates)
    )
    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": (
                "Bạn xếp hạng các đoạn tài liệu sản phẩm Examino theo "
                "mức liên quan tới câu hỏi hỗ trợ. Chỉ xét đoạn nào "
                "thật sự chứa thông tin trả lời được câu hỏi. Trả về "
                "object JSON: {\"order\": [chỉ số các đoạn, liên quan "
                "nhất trước]} — gồm đủ mọi chỉ số, không bỏ sót."
            )},
            {"role": "user", "content": (
                f"CÂU HỎI:\n{question}\n\nCÁC ĐOẠN TÀI LIỆU:\n{listing}"
            )},
        ],
        "temperature": 0.0,
        "max_tokens": 2000,
        "response_format": {"type": "json_object"},
    }
    try:
        result = call_deepseek(payload)
        text = result["choices"][0]["message"]["content"]
        order = parse_json_reply(text).get("order", [])
        seen, ranked = set(), []
        for index in order:
            if isinstance(index, int) and 0 <= index < len(candidates) \
                    and index not in seen:
                seen.add(index)
                ranked.append(candidates[index])
        ranked.extend(c for i, c in enumerate(candidates) if i not in seen)
        return ranked
    except (Exception, SystemExit) as error:  # noqa: BLE001 — deliberate graceful fallback; parse_json_reply raises SystemExit on empty Flash replies
        print(f"rerank failed ({error}); keeping fusion order",
              file=sys.stderr)
        return candidates


def retrieve(remote, question):
    """Hybrid retrieval: semantic + keyword, merged by rank fusion.

    Neither method alone is reliable on colloquial support questions
    (2026-12-06: keyword found nothing, semantic ranked the wrong
    feature first; 2026-12-10: both missed the Quick Test docs).
    The question is rewritten into doc vocabulary, both retrievers
    return their top 12, and reciprocal rank fusion picks the final
    6. Each method degrades gracefully on its own failure so the
    stage-2 flow keeps working.
    """
    rewritten = rewrite_query(question)
    rankings, index_meta = [], None
    try:
        semantic = retrieve_semantic(remote, rewritten)
        rankings.append(semantic["chunks"])
        index_meta = semantic.get("index")
    except (Exception, SystemExit) as error:  # noqa: BLE001 — deliberate graceful fallback; parse_json_reply raises SystemExit on empty Flash replies
        print(f"semantic retrieval failed ({error})", file=sys.stderr)
    try:
        keyword = json.loads(remote.run(
            f"{RETRIEVE_CMD} --query {json.dumps(rewritten)} --top 12"))
        if keyword.get("chunks"):
            rankings.append(keyword["chunks"])
    except (Exception, SystemExit) as error:  # noqa: BLE001 — deliberate graceful fallback; parse_json_reply raises SystemExit on empty Flash replies
        print(f"keyword retrieval failed ({error})", file=sys.stderr)
    if not rankings:
        raise RuntimeError("both semantic and keyword retrieval failed")

    fused = {}
    for ranking in rankings:
        for rank, chunk in enumerate(ranking, 1):
            key = (chunk["source"], chunk.get("heading"))
            entry = fused.setdefault(key, {"chunk": chunk, "score": 0.0})
            # Second-brain notes are written in the asker's language
            # and approved by Tai; they outrank product docs, which
            # stay as the fallback layer for deep detail.
            weight = 1.5 if chunk["source"].startswith("vault/") else 1.0
            entry["score"] += weight / (60 + rank)
    merged = sorted(fused.values(), key=lambda e: e["score"], reverse=True)
    # Per-source caps (Tai duyệt sửa 2026-12-22): one long note used
    # to fill 5 of the final 6 slots and crowd out the on-topic
    # note entirely (eval case trang-de-san, failed both runs).
    # Cap 3 chunks per source among rerank candidates and 2 in the
    # final pick, so a strong source still leads but other sources
    # get seen.
    candidates, per_source = [], {}
    for entry in merged:
        source = entry["chunk"]["source"]
        if per_source.get(source, 0) >= 3:
            continue
        per_source[source] = per_source.get(source, 0) + 1
        candidates.append(dict(entry["chunk"],
                               score=round(entry["score"], 4)))
        if len(candidates) >= 12:
            break
    candidates = rerank(question, candidates)
    picked, total, per_source = [], 0, {}
    for chunk in candidates:
        if len(picked) >= 6 or total + len(chunk["text"]) > 14000:
            continue
        if per_source.get(chunk["source"], 0) >= 2:
            continue
        per_source[chunk["source"]] = per_source.get(chunk["source"], 0) + 1
        picked.append(chunk)
        total += len(chunk["text"])
    return {
        "chunks": picked,
        "method": "hybrid" if len(rankings) == 2 else "single",
        "index": index_meta,
        "rewrittenQuery": rewritten,
    }


def draft_all(remote, dry_run):
    state = load_answer_state(remote)
    results = []
    for decision, message in pending_howto(remote, state):
        question = message.get("content", "")
        found = retrieve(remote, f"{decision.get('summary', '')} — {question}")
        draft, usage = ask_deepseek(question, found["chunks"])
        row = {
            "cliMsgId": decision.get("cliMsgId"),
            "time": datetime.now(timezone.utc).isoformat(),
            "question": question,
            "summary": decision.get("summary"),
            "grounded": bool(draft.get("grounded")),
            "answer": draft.get("answer"),
            "missing": draft.get("missing"),
            "sources": sorted({c["source"] for c in found["chunks"]}),
            "hits": [
                {"source": c["source"], "heading": c.get("heading"),
                 "score": c.get("score")}
                for c in found["chunks"]
            ],
            "retrieval": found.get("method"),
            "rewrittenQuery": found.get("rewrittenQuery"),
            "indexCommit": (found.get("index") or {}).get("examinoCommit"),
            "usage": usage,
        }
        results.append(row)
        if not dry_run:
            remote.append_jsonl(DRAFTS_PATH, [row])
            state.setdefault("drafted", []).append(str(decision.get("cliMsgId")))
            remote.write_json(ANSWER_STATE_PATH, state)
    return results


def post_approved(remote, target_id):
    state = load_answer_state(remote)
    if target_id in state.get("posted", []):
        raise SystemExit(f"{target_id} was already posted")
    drafts = [d for d in remote.read_jsonl(DRAFTS_PATH)
              if str(d.get("cliMsgId")) == target_id and d.get("grounded")]
    if not drafts:
        raise SystemExit(f"no grounded draft found for {target_id}")
    messages = {message_id(m): m for m in remote.read_jsonl(MESSAGES_PATH)}
    target = messages.get(target_id)
    if target is None:
        raise SystemExit(f"original message {target_id} not found")
    remote.append_jsonl(OUTBOX_PATH, outbox_entries(
        target.get("groupId"), drafts[-1]["answer"],
        target.get("rawData")))
    state.setdefault("posted", []).append(target_id)
    remote.write_json(ANSWER_STATE_PATH, state)
    return {"status": "posted", "cliMsgId": target_id}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="draft without recording anything")
    parser.add_argument("--post", metavar="CLI_MSG_ID",
                        help="queue the approved draft for this message id")
    args = parser.parse_args()

    remote = LocalStore()
    if args.post:
        print(json.dumps(post_approved(remote, args.post), ensure_ascii=False))
        return
    results = draft_all(remote, args.dry_run)
    print(json.dumps({
        "status": "dry_run" if args.dry_run else "drafted",
        "count": len(results),
        "drafts": results,
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
