#!/usr/bin/env python3
"""Examino IT Agent — doc retriever for the stage-2 answer brain.

Runs ON the mini PC (it needs local access to the Examino repo) and is
called over SSH by brain/answer.py. Given a support question, it scores
sections of the product documentation by keyword hits and prints the
best-matching sections as JSON — the grounding context the answer
drafter is allowed to use. Nothing outside the returned sections may
be treated as product fact by the drafter.

Corpus: feature READMEs, ADRs, business docs and CONTEXT.md of the
Examino repo. Sections are split on markdown headings; oversized
sections are split further on blank lines.

Usage:
  retrieve.py --query "câu hỏi gốc" [--max-chars 14000] [--top 6]
  retrieve.py --dump-chunks            all corpus chunks as JSON
  retrieve.py --search-vector --vector-file q.json [--top 6]
      cosine search over data/doc-index.json (built by build_index.py)
"""
import argparse
import glob
import json
import re

REPO = "/home/nov/Developer/examino"
CORPUS_PATTERNS = [
    f"{REPO}/docs/features/*/README.md",
    f"{REPO}/docs/adr/*.md",
    f"{REPO}/docs/business/*.md",
    f"{REPO}/docs/getting-started.md",
    f"{REPO}/CONTEXT.md",
]

# Second brain: curated Markdown knowledge written for the bot in the
# asker's language (repo phanvantai/examino-brain, private). Searched
# alongside the product docs and ranked above them in answer.py.
# ca-ho-tro/ and trung-tam/ are deliberately excluded for now: case
# and per-centre notes must only surface for their own centre, which
# needs per-centre scoping in retrieval (not built yet).
VAULT = "/home/nov/Developer/examino-brain"
VAULT_PATTERNS = [
    f"{VAULT}/tinh-nang/*.md",
    f"{VAULT}/cau-hoi-thuong-gap/*.md",
]

STOPWORDS = {
    "cách", "làm", "sao", "thế", "nào", "cho", "của", "và", "là", "có",
    "không", "được", "khi", "thì", "mình", "bên", "em", "anh", "chị",
    "một", "các", "những", "này", "đó", "với", "trong", "trên", "về",
    "hỏi", "xin", "muốn", "cần", "hiện", "đang", "đã", "sẽ", "lại",
    "vào", "ra", "lên", "ạ", "nhé", "ơi", "giúp", "báo", "thông", "tin",
}

# Topic expansions: a trigger word in the question pulls in the doc
# vocabulary for that topic, so Vietnamese support phrasing matches the
# (mixed Vietnamese/English) documentation.
EXPANSIONS = {
    "học phí": ["billing", "khoản thu", "sổ học phí", "ghi nhận thanh toán", "còn nợ"],
    "thanh toán": ["billing", "khoản thu", "ghi nhận thanh toán", "đã đóng"],
    "đóng tiền": ["billing", "ghi nhận thanh toán", "đã đóng", "tiền dư"],
    "tiền": ["billing", "khoản thu", "thanh toán"],
    "xếp lớp": ["placement", "ghi danh", "enrollment", "chưa xếp lớp", "học viên mới"],
    "lớp": ["classroom", "placement", "ghi danh"],
    "học sinh": ["học viên", "student", "ghi danh"],
    "học viên": ["student", "ghi danh", "placement"],
    "app": ["mobile", "expo", "pwa"],
    "mobile": ["expo", "pwa", "app"],
    "điện thoại": ["mobile", "pwa", "app"],
    "điểm danh": ["attendance", "điểm danh", "buổi học"],
    "bài tập": ["homework", "bài tập về nhà"],
    "thi": ["exam", "quick test", "attempt"],
    "test": ["quick test", "bài kiểm tra", "kiểm tra của lớp", "đề thi"],
    "kiểm tra": ["quick test", "bài kiểm tra của lớp", "đề thi", "exam"],
    "link": ["quick test", "công khai"],
    "lịch": ["calendar", "lịch học", "thời khoá biểu"],
}


def is_noise_heading(heading):
    """Dev-facing sections that pollute support retrieval.

    The corpus is product documentation written for developers, so it
    carries software-testing sections ("Tests", "Tests bảo vệ
    contract", "UI verification") that match support questions about
    student tests far better than the feature docs do — seen live on
    2026-12-10, when "link test cho các cấp học" retrieved dev-test
    chunks instead of the Quick Test / class-tests docs. A support
    answer must never be grounded in these sections.
    """
    heading = (heading or "").strip()
    return (
        heading == "Tests"
        or heading.startswith("Tests ")
        or "UI verification" in heading
        or "bảo vệ contract" in heading
        or "bảo vệ flow" in heading
    )


def extract_keywords(query):
    """Question words (minus stopwords) plus topic expansions."""
    lowered = query.lower()
    keywords = []
    for phrase, extra in EXPANSIONS.items():
        if phrase in lowered:
            keywords.extend(extra)
    words = re.findall(r"[a-zà-ỹđ]{3,}", lowered)
    keywords.extend(w for w in words if w not in STOPWORDS)
    # Longest first so phrases win over single words when scoring.
    return sorted(set(keywords), key=len, reverse=True)


def split_sections(text):
    """Split markdown into (heading, body) chunks of at most ~3000 chars.

    The Examino docs state one business rule per top-level bullet, so
    oversized sections are packed from bullet/paragraph units instead
    of being cut at a fixed character offset — a blind cut can slice
    the one rule that matters in half (seen on the billing README).
    """
    chunks = []
    heading, lines = "", []
    for line in text.splitlines():
        if line.startswith("#") and lines:
            chunks.append((heading, "\n".join(lines)))
            heading, lines = line.lstrip("# ").strip(), [line]
        elif line.startswith("#"):
            heading = line.lstrip("# ").strip()
            lines = [line]
        else:
            lines.append(line)
    if lines:
        chunks.append((heading, "\n".join(lines)))

    sized = []
    for heading, body in chunks:
        if len(body) <= 3000:
            sized.append((heading, body))
            continue
        units = re.split(r"\n(?=- \*\*)|\n\n", body)
        current = ""
        for unit in units:
            unit = unit.strip("\n")
            if not unit:
                continue
            if len(unit) > 3000:  # a single oversized unit: hard-split it
                if current:
                    sized.append((heading, current))
                    current = ""
                while len(unit) > 3000:
                    sized.append((heading, unit[:3000]))
                    unit = unit[3000:]
                current = unit
            elif len(current) + len(unit) + 1 > 3000:
                sized.append((heading, current))
                current = unit
            else:
                current = f"{current}\n{unit}" if current else unit
        if current:
            sized.append((heading, current))
    return sized


INDEX_PATH = "/home/nov/Developer/examino-it-agent/data/doc-index.json"


def parse_frontmatter(text):
    """(meta, body) for the tiny YAML subset vault notes use."""
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end == -1:
        return {}, text
    meta = {}
    for line in text[4:end].splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            meta[key.strip()] = value.strip()
    return meta, text[end + 5:]


def vault_chunks():
    """Approved second-brain notes as chunks.

    Only notes Tai has approved (frontmatter `trang-thai: da-duyet`)
    enter retrieval — the approval rule enforced in code, not by
    convention. Each chunk carries the note title (the question as
    users ask it) so a retrieved section keeps its context.
    """
    chunks = []
    for pattern in VAULT_PATTERNS:
        for path in sorted(glob.glob(pattern)):
            if path.endswith("/README.md"):
                continue
            try:
                text = open(path, encoding="utf-8").read()
            except OSError:
                continue
            meta, body = parse_frontmatter(text)
            if meta.get("trang-thai") != "da-duyet":
                continue
            title = ""
            for line in body.splitlines():
                if line.startswith("# "):
                    title = line[2:].strip()
                    break
            source = "vault/" + path.replace(VAULT + "/", "")
            for heading, section in split_sections(body):
                section = section.strip()
                if not section or is_noise_heading(heading):
                    continue
                chunks.append({
                    "source": source,
                    "heading": (f"{title} › {heading}"
                                if heading and heading != title else title),
                    "text": (section if section.startswith("# ")
                             else f"# {title}\n\n{section}"),
                })
    return chunks


def corpus_chunks():
    """Every chunk of the corpus, deduplicated, in stable order."""
    seen, chunks = set(), []
    for pattern in CORPUS_PATTERNS:
        for path in sorted(glob.glob(pattern)):
            try:
                text = open(path, encoding="utf-8").read()
            except OSError:
                continue
            for heading, body in split_sections(text):
                body = body.strip()
                key = (path, heading, body)
                if not body or key in seen or is_noise_heading(heading):
                    continue
                seen.add(key)
                chunks.append({
                    "source": path.replace(REPO + "/", ""),
                    "heading": heading,
                    "text": body,
                })
    chunks.extend(vault_chunks())
    return chunks


def search_vector(args):
    index = json.load(open(args.index, encoding="utf-8"))
    query = json.load(open(args.vector_file, encoding="utf-8"))["vector"]
    scored = []
    for chunk in index["chunks"]:
        if is_noise_heading(chunk.get("heading")):
            continue
        vector = chunk["vector"]
        score = sum(q * v for q, v in zip(query, vector))  # both normalized
        scored.append({**{k: chunk[k] for k in ("source", "heading", "text")},
                       "score": round(score, 4)})
    scored.sort(key=lambda c: c["score"], reverse=True)
    picked, total = [], 0
    for chunk in scored:
        if len(picked) >= args.top or total + len(chunk["text"]) > args.max_chars:
            continue
        picked.append(chunk)
        total += len(chunk["text"])
    print(json.dumps({
        "chunks": picked,
        "total_chars": total,
        "index": {k: index.get(k) for k in ("model", "dims", "examinoCommit", "builtAt")},
    }, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--query")
    parser.add_argument("--dump-chunks", action="store_true")
    parser.add_argument("--search-vector", action="store_true")
    parser.add_argument("--vector-file")
    parser.add_argument("--index", default=INDEX_PATH)
    parser.add_argument("--max-chars", type=int, default=14000)
    parser.add_argument("--top", type=int, default=6)
    args = parser.parse_args()

    if args.dump_chunks:
        print(json.dumps({"chunks": corpus_chunks()}, ensure_ascii=False))
        return
    if args.search_vector:
        search_vector(args)
        return
    if not args.query:
        parser.error("--query is required unless --dump-chunks/--search-vector")

    keywords = extract_keywords(args.query)
    scored = []
    for chunk in corpus_chunks():
        haystack = chunk["text"].lower()
        hits = {kw: haystack.count(kw) for kw in keywords}
        hits = {kw: n for kw, n in hits.items() if n}
        if len(hits) < 2 and sum(hits.values()) < 3:
            continue
        scored.append({
            "source": chunk["source"],
            "heading": chunk["heading"],
            "score": sum(hits.values()) + 3 * len(hits),
            "matched": sorted(hits),
            "text": chunk["text"],
        })

    scored.sort(key=lambda c: c["score"], reverse=True)
    picked, total = [], 0
    for chunk in scored:
        if len(picked) >= args.top or total + len(chunk["text"]) > args.max_chars:
            continue
        picked.append(chunk)
        total += len(chunk["text"])

    print(json.dumps({
        "keywords": keywords,
        "chunks": picked,
        "total_chars": total,
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
