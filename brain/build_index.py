#!/usr/bin/env python3
"""Examino IT Agent — build the semantic doc index for stage 2 (RAG).

Chunks the Examino product documentation (via brain/retrieve.py
--dump-chunks on the mini PC), embeds every chunk with Gemini
gemini-embedding-001 (taskType=RETRIEVAL_DOCUMENT, 768 dimensions,
L2-normalized), and stores the index on the mini PC at
data/doc-index.json together with the Examino repo commit it was
built from — so a stale index is detectable at a glance.

Runs from the Muse VM because the Gemini credential lives in the
Secure Vault connector (custom.gemini). Rebuild after the Examino
repo on the mini PC is updated.

Usage:
  build_index.py [--dry-run]
"""
import argparse
import importlib.util
import json
import math
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import add_surrogate_to_request, read_json_response

GEMINI_HOST = "generativelanguage.googleapis.com"
CONNECTOR = "custom.gemini"
MODEL = "gemini-embedding-001"
DIMS = 768
BATCH_SIZE = 50

_spec = importlib.util.spec_from_file_location(
    "answer", "/home/hatch/workspace/projects/examino-it-agent-brain/answer.py")
_answer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_answer)
Remote = _answer.Remote
REMOTE_DIR = _answer.REMOTE_DIR
INDEX_PATH = f"{REMOTE_DIR}/data/doc-index.json"
EXAMINO_DIR = "/home/nov/Developer/examino"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


class GeminiHTTPError(Exception):
    def __init__(self, code, detail):
        super().__init__(f"Gemini HTTP {code}: {detail}")
        self.code = code


def gemini_post(path, body):
    request = urllib.request.Request(
        f"https://{GEMINI_HOST}/v1beta/{path}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    add_surrogate_to_request(request, CONNECTOR, allowed_hosts=[GEMINI_HOST])
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=120) as response:
            return read_json_response(response)
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:500]
        raise GeminiHTTPError(error.code, detail) from error


def normalize(vector):
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [round(v / norm, 6) for v in vector]


def embed_batch(texts):
    body = {"requests": [{
        "model": f"models/{MODEL}",
        "content": {"parts": [{"text": text}]},
        "taskType": "RETRIEVAL_DOCUMENT",
        "outputDimensionality": DIMS,
    } for text in texts]}
    # Tai's key is on the Gemini free tier for embeddings: 30,000
    # tokens/minute. Pace batches to stay under it and retry on 429.
    for attempt in (1, 2, 3, 4):
        try:
            result = gemini_post(f"models/{MODEL}:batchEmbedContents", body)
            break
        except GeminiHTTPError as error:
            if error.code != 429 or attempt == 4:
                raise SystemExit(str(error)) from error
            print("429 quota — waiting 65s", file=sys.stderr)
            time.sleep(65)
    embeddings = result.get("embeddings", [])
    if len(embeddings) != len(texts):
        raise SystemExit(
            f"Gemini returned {len(embeddings)} embeddings for {len(texts)} texts")
    return [normalize(e["values"]) for e in embeddings]


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="fetch and count chunks without embedding")
    args = parser.parse_args()

    remote = Remote()
    commit = remote.run(f"git -C {EXAMINO_DIR} rev-parse HEAD").strip()
    dumped = json.loads(remote.run(
        f"python3 {REMOTE_DIR}/brain/retrieve.py --dump-chunks"))
    chunks = dumped["chunks"]
    total_chars = sum(len(c["text"]) for c in chunks)
    print(json.dumps({
        "chunks": len(chunks),
        "total_chars": total_chars,
        "approx_tokens": round(total_chars / 3.5),
        "examinoCommit": commit,
        "dry_run": args.dry_run,
    }, ensure_ascii=False))
    if args.dry_run:
        return

    indexed = []
    for start in range(0, len(chunks), BATCH_SIZE):
        batch = chunks[start:start + BATCH_SIZE]
        if start:
            # Spread batches across the free tier's per-minute token
            # budget (~30k tokens/min; target ~28k to keep headroom).
            batch_tokens = sum(len(c["text"]) for c in batch) / 3.5
            time.sleep(min(65, batch_tokens / 28000 * 60))
        vectors = embed_batch([c["text"] for c in batch])
        for chunk, vector in zip(batch, vectors):
            indexed.append({**chunk, "vector": vector})
        print(f"embedded {len(indexed)}/{len(chunks)}", file=sys.stderr)

    index = {
        "model": MODEL,
        "dims": DIMS,
        "builtAt": datetime.now(timezone.utc).isoformat(),
        "examinoCommit": commit,
        "chunks": indexed,
    }
    payload = json.dumps(index, ensure_ascii=False)
    tmp = INDEX_PATH + ".tmp"
    remote.run(f"cat > {tmp} && mv {tmp} {INDEX_PATH}", stdin=payload)
    print(json.dumps({
        "status": "built",
        "chunks": len(indexed),
        "index_mb": round(len(payload.encode("utf-8")) / 1e6, 2),
        "examinoCommit": commit,
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
