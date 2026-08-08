from __future__ import annotations

import csv
import json
from dataclasses import asdict
from pathlib import Path

from .schemas import EnglishCard, PipelineRun, SubtitleBlock


def _fmt_srt_time(seconds: float) -> str:
    if seconds < 0:
        seconds = 0.0
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _fmt_vtt_time(seconds: float) -> str:
    return _fmt_srt_time(seconds).replace(",", ".")


def write_srt(cards: list[EnglishCard], path: Path, *, text_attr: str = "english_text") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    blocks: list[str] = []
    for i, c in enumerate(cards, start=1):
        text = getattr(c, text_attr) or ""
        blocks.append(
            f"{i}\n{_fmt_srt_time(c.start)} --> {_fmt_srt_time(c.end)}\n{text}\n"
        )
    path.write_text("\n".join(blocks), encoding="utf-8")


def write_vtt(cards: list[EnglishCard], path: Path, *, text_attr: str = "english_text") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["WEBVTT", ""]
    for c in cards:
        text = getattr(c, text_attr) or ""
        lines.append(f"{_fmt_vtt_time(c.start)} --> {_fmt_vtt_time(c.end)}")
        lines.append(text)
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def write_txt(cards: list[EnglishCard], path: Path, *, text_attr: str = "english_text") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join((getattr(c, text_attr) or "").replace("\n", " ") for c in cards if getattr(c, text_attr))
    path.write_text(text + "\n", encoding="utf-8")


def write_review_csv(cards: list[EnglishCard], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "card_id", "start", "end", "duration", "cps",
            "tamil_text", "english_text", "flags",
        ])
        for c in cards:
            writer.writerow([
                c.id,
                _fmt_srt_time(c.start),
                _fmt_srt_time(c.end),
                f"{c.duration:.2f}",
                f"{c.cps:.2f}",
                (c.tamil_text or "").replace("\n", " "),
                (c.english_text or "").replace("\n", " "),
                "|".join(c.flags),
            ])


def write_segments_json(run: PipelineRun, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(run.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")


def write_tamil_srt_from_blocks(blocks: list[SubtitleBlock], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    chunks: list[str] = []
    for i, b in enumerate(blocks, start=1):
        chunks.append(
            f"{i}\n{_fmt_srt_time(b.start)} --> {_fmt_srt_time(b.end)}\n{b.tamil_text}\n"
        )
    path.write_text("\n".join(chunks), encoding="utf-8")


def write_tamil_vtt_from_blocks(blocks: list[SubtitleBlock], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["WEBVTT", ""]
    for b in blocks:
        lines.append(f"{_fmt_vtt_time(b.start)} --> {_fmt_vtt_time(b.end)}")
        lines.append(b.tamil_text)
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def write_tamil_txt_from_blocks(blocks: list[SubtitleBlock], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(b.tamil_text for b in blocks if b.tamil_text)
    path.write_text(text + "\n", encoding="utf-8")
