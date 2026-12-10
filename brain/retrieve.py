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
    for pattern in CORPUS_PATTERNS:
        for path in glob.glob(pattern):
            try:
                text = open(path, encoding="utf-8").read()
            except OSError:
                continue
            for heading, body in split_sections(text):
                if is_noise_heading(heading):
                    continue
                haystack = body.lower()
                hits = {kw: haystack.count(kw) for kw in keywords}
                hits = {kw: n for kw, n in hits.items() if n}
                if len(hits) < 2 and sum(hits.values()) < 3:
                    continue
                scored.append({
                    "source": path.replace(REPO + "/", ""),
                    "heading": heading,
                    "score": sum(hits.values()) + 3 * len(hits),
                    "matched": sorted(hits),
                    "text": body.strip(),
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
