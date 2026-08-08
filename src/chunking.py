from __future__ import annotations

from typing import Any

from .schemas import AsrSegment, SubtitleBlock, make_block_id

# Tamil danda / English sentence terminators worth respecting as soft boundaries.
_HARD_PUNCT = (".", "?", "!", "।", "॥")


def build_blocks(segments: list[AsrSegment], cfg: dict[str, Any]) -> list[SubtitleBlock]:
    """Merge consecutive ASR segments into subtitle-friendly Tamil blocks.

    The merger respects:
      - hard pause splits (config.chunking.hard_split_pause_above_seconds)
      - sentence terminators
      - max block duration
    """
    if not segments:
        return []

    ccfg = cfg["chunking"]
    max_dur = float(ccfg["max_block_duration_seconds"])
    merge_pause = float(ccfg["merge_pause_below_seconds"])
    hard_split = float(ccfg["hard_split_pause_above_seconds"])

    blocks: list[SubtitleBlock] = []
    cur_ids: list[str] = []
    cur_texts: list[str] = []
    cur_start = segments[0].start
    cur_end = segments[0].start  # will be advanced on first segment

    def flush() -> None:
        if not cur_ids:
            return
        text = " ".join(t.strip() for t in cur_texts if t.strip())
        if not text:
            return
        blocks.append(SubtitleBlock(
            id=make_block_id(cur_start, cur_end, text),
            start=cur_start,
            end=cur_end,
            source_asr_ids=list(cur_ids),
            tamil_text=text,
        ))

    prev_end: float | None = None
    for seg in segments:
        text = (seg.normalized_text or seg.raw_text).strip()
        if not text:
            continue

        pause = (seg.start - prev_end) if prev_end is not None else 0.0
        candidate_dur = seg.end - cur_start if cur_ids else (seg.end - seg.start)

        force_split = False
        if cur_ids:
            if pause >= hard_split:
                force_split = True
            elif candidate_dur > max_dur:
                force_split = True
            elif pause >= merge_pause and cur_texts and cur_texts[-1].rstrip().endswith(_HARD_PUNCT):
                force_split = True

        if force_split:
            flush()
            cur_ids = []
            cur_texts = []
            cur_start = seg.start

        if not cur_ids:
            cur_start = seg.start

        cur_ids.append(seg.id)
        cur_texts.append(text)
        cur_end = seg.end
        prev_end = seg.end

    flush()
    return blocks
