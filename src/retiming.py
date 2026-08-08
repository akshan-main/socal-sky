from __future__ import annotations

import re
from typing import Any

from .schemas import EnglishCard, SubtitleBlock, make_card_id

FLAG_HIGH_CPS = "HIGH_CPS"
FLAG_TOO_SHORT = "TOO_SHORT"
FLAG_TOO_LONG = "TOO_LONG"
FLAG_EMPTY_TRANSLATION = "EMPTY_TRANSLATION"
FLAG_TIMING_DRIFT = "TIMING_DRIFT_RISK"

_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_SPACE_RE = re.compile(r"\s+")


def _cps(text: str, duration: float) -> float:
    if duration <= 0:
        return float("inf")
    return len(text) / duration


def _wrap_lines(text: str, max_chars: int, max_lines: int) -> str:
    """Wrap text to at most max_lines, each at most max_chars long.

    Greedy word-based packing. If the text won't fit in max_lines * max_chars
    the wrapper still returns the full text (truncation is the splitter's job,
    not the wrapper's).
    """
    words = text.split()
    if not words:
        return ""
    lines: list[str] = []
    cur = ""
    for w in words:
        candidate = (cur + " " + w).strip() if cur else w
        if len(candidate) <= max_chars or not cur:
            cur = candidate
        else:
            lines.append(cur)
            cur = w
            if len(lines) >= max_lines - 1:
                # last line takes the rest
                rest = [cur, *words[words.index(w) + 1:]]
                lines.append(" ".join(rest))
                return "\n".join(lines)
    if cur:
        lines.append(cur)
    return "\n".join(lines)


def _split_english_into_chunks(text: str, target_chars: int) -> list[str]:
    """Split English text into roughly target_chars-sized chunks.

    Prefers sentence boundaries; falls back to comma boundaries; falls back to
    hard word splits. Returns at least one chunk.
    """
    text = _SPACE_RE.sub(" ", text).strip()
    if not text:
        return [""]

    if len(text) <= target_chars:
        return [text]

    # Sentence-level first.
    sentences = [s.strip() for s in _SENT_SPLIT_RE.split(text) if s.strip()]
    if len(sentences) > 1:
        out: list[str] = []
        buf = ""
        for s in sentences:
            candidate = (buf + " " + s).strip() if buf else s
            if len(candidate) <= target_chars or not buf:
                buf = candidate
            else:
                out.append(buf)
                buf = s
        if buf:
            out.append(buf)
        # If any sentence chunk is still too long, recursively split it on commas.
        refined: list[str] = []
        for chunk in out:
            if len(chunk) <= target_chars:
                refined.append(chunk)
            else:
                refined.extend(_split_by_commas_or_words(chunk, target_chars))
        return refined

    return _split_by_commas_or_words(text, target_chars)


def _split_by_commas_or_words(text: str, target_chars: int) -> list[str]:
    if "," in text:
        parts = [p.strip() for p in text.split(",") if p.strip()]
        out: list[str] = []
        buf = ""
        for p in parts:
            candidate = (buf + ", " + p).strip() if buf else p
            if len(candidate) <= target_chars or not buf:
                buf = candidate
            else:
                out.append(buf)
                buf = p
        if buf:
            out.append(buf)
        if all(len(c) <= target_chars for c in out):
            return out

    # Hard word-level split.
    words = text.split()
    out = []
    buf = ""
    for w in words:
        candidate = (buf + " " + w).strip() if buf else w
        if len(candidate) <= target_chars or not buf:
            buf = candidate
        else:
            out.append(buf)
            buf = w
    if buf:
        out.append(buf)
    return out or [text]


def proportional_resegment(
    block: SubtitleBlock,
    english_text: str,
    cfg: dict[str, Any],
) -> list[EnglishCard]:
    """Split an English translation into cards proportional to character count,
    enforce subtitle constraints, and emit per-card flags."""
    scfg = cfg["subtitles"]
    max_lines = int(scfg["max_lines"])
    max_chars_per_line = int(scfg["max_chars_per_line"])
    min_dur = float(scfg["min_duration_seconds"])
    max_dur = float(scfg["max_duration_seconds"])
    max_cps_en = float(scfg["max_cps_english"])

    english_text = _SPACE_RE.sub(" ", english_text or "").strip()
    if not english_text:
        card = EnglishCard(
            id=make_card_id(block.start, block.end, "<empty>"),
            start=block.start,
            end=block.end,
            source_block_id=block.id,
            english_text="",
            cps=0.0,
            split_strategy="proportional_split",
            flags=[FLAG_EMPTY_TRANSLATION],
            tamil_text=block.tamil_text,
        )
        return [card]

    target_chars = max_lines * max_chars_per_line
    chunks = _split_english_into_chunks(english_text, target_chars)

    total_chars = sum(len(c) for c in chunks) or 1
    block_duration = block.duration
    cursor = block.start
    cards: list[EnglishCard] = []

    for i, chunk in enumerate(chunks):
        share = len(chunk) / total_chars
        raw_dur = block_duration * share
        # Bound by min/max so each card is readable.
        dur = max(min_dur, min(max_dur, raw_dur))
        start = cursor
        end = start + dur

        # Don't run past the block end on the last card.
        if i == len(chunks) - 1:
            end = max(start + min_dur, block.end)

        cursor = end

        wrapped = _wrap_lines(chunk, max_chars_per_line, max_lines)
        cps = _cps(chunk, end - start)
        flags: list[str] = []
        if cps > max_cps_en:
            flags.append(FLAG_HIGH_CPS)
        if (end - start) < min_dur:
            flags.append(FLAG_TOO_SHORT)
        if (end - start) > max_dur + 0.5:
            flags.append(FLAG_TOO_LONG)
        if abs(raw_dur - (end - start)) > 0.5:
            flags.append(FLAG_TIMING_DRIFT)

        cards.append(EnglishCard(
            id=make_card_id(start, end, wrapped),
            start=start,
            end=end,
            source_block_id=block.id,
            english_text=wrapped,
            cps=round(cps, 2),
            split_strategy="proportional_split",
            flags=flags,
            tamil_text=block.tamil_text,
        ))

    # Fix any leftover overlap caused by min_dur stretching: clamp each card's
    # end to the next card's start, preserving min_dur where possible.
    for i in range(len(cards) - 1):
        if cards[i].end > cards[i + 1].start:
            cards[i].end = cards[i + 1].start

    return cards


def cards_for_tamil(block: SubtitleBlock) -> list[EnglishCard]:
    """Build a single 'Tamil-only' card for a block, used to emit the Tamil SRT
    when we don't translate. Useful as the bottom-half of the audit layer."""
    return [EnglishCard(
        id=make_card_id(block.start, block.end, block.tamil_text),
        start=block.start,
        end=block.end,
        source_block_id=block.id,
        english_text=block.tamil_text,
        cps=_cps(block.tamil_text, block.duration),
        split_strategy="tamil_pass",
        flags=[],
        tamil_text=block.tamil_text,
    )]
