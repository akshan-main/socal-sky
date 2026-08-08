from __future__ import annotations

import re
from collections import Counter
from typing import Any

from .schemas import AsrSegment

FLAG_LOW_CONFIDENCE = "LOW_ASR_CONFIDENCE"
FLAG_POSSIBLE_HALLUCINATION = "POSSIBLE_HALLUCINATION"
FLAG_REPEATED_PHRASE = "REPEATED_PHRASE"
FLAG_CROSS_SCRIPT_GARBAGE = "CROSS_SCRIPT_GARBAGE"
FLAG_REPETITION_LOOP = "REPETITION_LOOP"
FLAG_SUSPICIOUS_DURATION = "SUSPICIOUS_DURATION"


_WS_RE = re.compile(r"\s+")

# Unicode ranges we treat as "expected" in a Tamil-language transcription:
#   - Tamil block (U+0B80..U+0BFF)
#   - Basic ASCII letters, digits, common punctuation (covers English
#     code-mixing of aviation terms etc.)
#   - Common Unicode punctuation/whitespace
_EXPECTED_CHAR_RE = re.compile(
    r"[஀-௿"           # Tamil
    r"A-Za-z0-9"                # ASCII alphanumerics
    r"\s"                       # whitespace
    r".,!?;:'\"()\-–—" # punctuation incl. en/em dash
    r"‘’“”" # curly quotes
    r"]"
)


def _normalize_for_match(text: str) -> str:
    return _WS_RE.sub(" ", text).strip().lower()


def _non_expected_char_ratio(text: str) -> float:
    """Fraction of characters that are NOT Tamil + ASCII + common punctuation.

    A clean Tamil segment scores ~0. A segment with German/Greek/Cyrillic/CJK
    garbage tokens mixed in scores high. Used to catch Whisper's
    cross-language hallucinations.
    """
    if not text:
        return 0.0
    total = 0
    bad = 0
    for ch in text:
        if ch.isspace():
            continue
        total += 1
        if not _EXPECTED_CHAR_RE.match(ch):
            bad += 1
    return (bad / total) if total else 0.0


def _has_repetition_loop(text: str, *, n: int = 3, min_repeats: int = 4) -> bool:
    """True if any n-gram of tokens repeats `min_repeats`+ times.

    Catches Whisper's "τας τας τας τας ..." decoder-loop failure mode and the
    "mattress mattress mattress" runs we saw in earlier output.
    """
    tokens = text.split()
    # Overlapping n-grams: to see one n-gram `min_repeats` times we need at
    # least n + (min_repeats - 1) tokens.
    if len(tokens) < n + min_repeats - 1:
        return False
    ngrams = [tuple(tokens[i : i + n]) for i in range(len(tokens) - n + 1)]
    counts = Counter(ngrams)
    return any(c >= min_repeats for c in counts.values())


def filter_segments(
    segments: list[AsrSegment],
    cfg: dict[str, Any],
) -> tuple[list[AsrSegment], list[AsrSegment]]:
    """Split segments into (kept, dropped).

    Filter order (cheapest checks first):
      1. Empty text -> drop.
      2. Confidence drop (high no_speech AND low avg_logprob) -> drop.
      3. Hallucination phrase blacklist (exact match) -> drop.
      4. Cross-script garbage ratio > threshold -> drop.
      5. N-gram repetition loop -> drop.
      6. Suspicious-duration check (very long single segment) -> drop.
      7. Low-confidence flag (kept, surfaced in CSV).
      8. Sliding-window dedup of repeated phrases -> drop after N.
    """
    fcfg = cfg["filtering"]
    drop_no_speech = float(fcfg["drop_no_speech_prob_above"])
    drop_logprob = float(fcfg["drop_avg_logprob_below"])
    flag_logprob = float(fcfg["flag_avg_logprob_below"])
    dedup_window = float(fcfg["dedup_window_seconds"])
    dedup_max = int(fcfg["dedup_max_repeats"])
    hallu_phrases = {p.lower() for p in fcfg.get("hallucination_phrases", [])}

    cross_script_threshold = float(fcfg.get("drop_cross_script_ratio_above", 0.20))
    repetition_ngram = int(fcfg.get("repetition_ngram_size", 3))
    repetition_min = int(fcfg.get("repetition_min_repeats", 4))
    drop_long_above = float(fcfg.get("drop_segment_duration_above", 15.0))

    pass1: list[AsrSegment] = []
    dropped: list[AsrSegment] = []

    for seg in segments:
        text = seg.normalized_text or seg.raw_text
        text_norm = _normalize_for_match(text)

        if not text_norm:
            dropped.append(seg)
            continue

        # 2. Confidence drop.
        if seg.no_speech_prob > drop_no_speech and seg.avg_logprob < drop_logprob:
            dropped.append(seg)
            continue

        # 3. Exact-phrase hallucination blacklist.
        if text_norm in hallu_phrases:
            seg.flags.append(FLAG_POSSIBLE_HALLUCINATION)
            dropped.append(seg)
            continue

        # 4. Cross-script garbage ratio.
        if _non_expected_char_ratio(text) > cross_script_threshold:
            seg.flags.append(FLAG_CROSS_SCRIPT_GARBAGE)
            dropped.append(seg)
            continue

        # 5. N-gram repetition loop.
        if _has_repetition_loop(text, n=repetition_ngram, min_repeats=repetition_min):
            seg.flags.append(FLAG_REPETITION_LOOP)
            dropped.append(seg)
            continue

        # 6. Suspicious duration (likely silence/music hallucination spanning
        #    many seconds with only a few generated tokens).
        if seg.duration > drop_long_above and len(text_norm.split()) < 15:
            seg.flags.append(FLAG_SUSPICIOUS_DURATION)
            dropped.append(seg)
            continue

        # 7. Low-confidence flag (kept).
        if seg.avg_logprob < flag_logprob:
            seg.flags.append(FLAG_LOW_CONFIDENCE)

        pass1.append(seg)

    # 8. Sliding-window dedup.
    kept: list[AsrSegment] = []
    window: list[AsrSegment] = []
    for seg in pass1:
        window = [w for w in window if seg.start - w.start <= dedup_window]
        window.append(seg)

        counts = Counter(_normalize_for_match(w.normalized_text or w.raw_text) for w in window)
        text_norm = _normalize_for_match(seg.normalized_text or seg.raw_text)

        if counts[text_norm] > dedup_max:
            seg.flags.append(FLAG_REPEATED_PHRASE)
            dropped.append(seg)
            continue

        kept.append(seg)

    return kept, dropped
