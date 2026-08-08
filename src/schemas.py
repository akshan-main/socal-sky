from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from typing import Any

SCHEMA_VERSION = "1.0"


def _short_hash(text: str, n: int = 6) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:n]


def _ts_token(seconds: float) -> str:
    # Encode as zero-padded centi-seconds for stable, sortable IDs.
    return f"{int(round(seconds * 100)):07d}"


def make_asr_id(start: float, end: float, text: str) -> str:
    return f"asr_{_ts_token(start)}_{_ts_token(end)}_{_short_hash(text)}"


def make_block_id(start: float, end: float, text: str) -> str:
    return f"block_{_ts_token(start)}_{_ts_token(end)}_{_short_hash(text)}"


def make_card_id(start: float, end: float, text: str) -> str:
    return f"card_{_ts_token(start)}_{_ts_token(end)}_{_short_hash(text)}"


@dataclass
class AsrSegment:
    id: str
    start: float
    end: float
    raw_text: str
    normalized_text: str
    avg_logprob: float
    no_speech_prob: float
    flags: list[str] = field(default_factory=list)

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass
class SubtitleBlock:
    id: str
    start: float
    end: float
    source_asr_ids: list[str]
    tamil_text: str
    flags: list[str] = field(default_factory=list)

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass
class EnglishCard:
    id: str
    start: float
    end: float
    source_block_id: str
    english_text: str
    cps: float
    split_strategy: str
    flags: list[str] = field(default_factory=list)
    tamil_text: str = ""  # populated for the review CSV

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass
class PipelineRun:
    schema_version: str
    audio_hash: str
    audio_path: str
    asr_model: str
    translator: str
    retiming_strategy: str
    glossary_hash: str
    segments: list[EnglishCard]
    blocks: list[SubtitleBlock]
    asr_segments: list[AsrSegment]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "audio_hash": self.audio_hash,
            "audio_path": self.audio_path,
            "asr_model": self.asr_model,
            "translator": self.translator,
            "retiming_strategy": self.retiming_strategy,
            "glossary_hash": self.glossary_hash,
            "asr_segments": [asdict(s) for s in self.asr_segments],
            "blocks": [asdict(b) for b in self.blocks],
            "segments": [asdict(c) for c in self.segments],
        }
