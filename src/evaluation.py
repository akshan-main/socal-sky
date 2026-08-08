from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .schemas import EnglishCard

_TS_LINE_RE = re.compile(
    r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s+-->\s+(\d{2}):(\d{2}):(\d{2})[,.](\d{3})"
)


def parse_srt_or_vtt(path: Path) -> list[tuple[float, float, str]]:
    """Minimal SRT/VTT parser → list of (start, end, text)."""
    raw = path.read_text(encoding="utf-8").splitlines()
    out: list[tuple[float, float, str]] = []
    i = 0
    n = len(raw)
    while i < n:
        m = _TS_LINE_RE.search(raw[i])
        if not m:
            i += 1
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(x) for x in m.groups())
        start = h1 * 3600 + m1 * 60 + s1 + ms1 / 1000
        end = h2 * 3600 + m2 * 60 + s2 + ms2 / 1000
        i += 1
        text_lines: list[str] = []
        while i < n and raw[i].strip():
            text_lines.append(raw[i].strip())
            i += 1
        out.append((start, end, " ".join(text_lines)))
    return out


def cps_stats(cards: list[EnglishCard], max_cps: float) -> dict[str, Any]:
    over = [c for c in cards if c.cps > max_cps]
    return {
        "cards": len(cards),
        "cps_violations": len(over),
        "cps_violation_pct": (len(over) / len(cards) * 100.0) if cards else 0.0,
        "avg_cps": (sum(c.cps for c in cards) / len(cards)) if cards else 0.0,
    }


def hallucination_count(asr_segments_with_flags: list[dict[str, Any]]) -> int:
    return sum(
        1 for s in asr_segments_with_flags
        if "POSSIBLE_HALLUCINATION" in s.get("flags", [])
    )


def score_against_gold(
    predicted_srt: Path,
    gold_srt: Path,
) -> dict[str, Any]:
    """Compare a predicted SRT against a hand-corrected gold SRT.

    Returns WER (lower is better) and chrF (higher is better). jiwer + sacrebleu
    are imported lazily so the rest of the pipeline doesn't require them.
    """
    pred = parse_srt_or_vtt(predicted_srt)
    gold = parse_srt_or_vtt(gold_srt)
    pred_text = " ".join(t for _, _, t in pred)
    gold_text = " ".join(t for _, _, t in gold)

    out: dict[str, Any] = {
        "pred_cards": len(pred),
        "gold_cards": len(gold),
    }

    try:
        import jiwer  # type: ignore
        out["wer"] = jiwer.wer(gold_text, pred_text)
    except ImportError:
        out["wer"] = None

    try:
        import sacrebleu  # type: ignore
        out["chrf"] = sacrebleu.sentence_chrf(pred_text, [gold_text]).score
    except ImportError:
        out["chrf"] = None

    return out
