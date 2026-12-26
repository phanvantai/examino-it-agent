"""Group-message shaping for the Examino IT Agent.

Rule (Tai, 2026-12-26): one group message stays short and
human-like. Anything longer is split into several small messages
instead of one wall of text with line breaks — paragraphs become
separate messages first, then long paragraphs split by sentence.
The bot (src/index.js) applies the same limit again at send time
as a safety net for manually queued outbox entries.
"""
import re

MAX_MESSAGE_CHARS = 320


def _split_long(text, limit):
    """Split one over-long paragraph by sentence, then by words."""
    sentences = re.split(r"(?<=[.!?…])\s+", text.strip())
    chunks, current = [], ""
    for sentence in sentences:
        pieces = [sentence]
        while len(pieces[0]) > limit:
            head = pieces[0][:limit]
            cut = head.rfind(" ")
            if cut <= 0:
                cut = limit
            pieces = [pieces[0][:cut].strip(), pieces[0][cut:].strip()]
            if pieces[0]:
                if current:
                    chunks.append(current)
                    current = ""
                chunks.append(pieces[0])
            pieces = [pieces[1]]
        piece = pieces[0]
        if not piece:
            continue
        if current and len(current) + 1 + len(piece) > limit:
            chunks.append(current)
            current = piece
        else:
            current = f"{current} {piece}".strip()
    if current:
        chunks.append(current)
    return chunks


def split_message(text, limit=MAX_MESSAGE_CHARS):
    """Split text into human-sized messages (<= limit chars each).

    Paragraph breaks always start a new message, so a three-
    paragraph reply arrives as three small messages."""
    chunks = []
    for paragraph in re.split(r"\n\s*\n", (text or "").strip()):
        paragraph = " ".join(paragraph.split())
        if not paragraph:
            continue
        if len(paragraph) <= limit:
            chunks.append(paragraph)
        else:
            chunks.extend(_split_long(paragraph, limit))
    return chunks or [""]


def outbox_entries(group_id, text, quote_data=None):
    """Outbox rows for one logical reply: quote on the first
    message only, the rest follow as plain small messages."""
    entries = []
    for index, chunk in enumerate(split_message(text)):
        entry = {"groupId": group_id, "msg": chunk}
        if index == 0 and quote_data:
            entry["quoteData"] = quote_data
        entries.append(entry)
    return entries
