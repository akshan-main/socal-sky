from __future__ import annotations

import json
import re
from pathlib import Path

from .cache import sha256_text
from .schemas import AsrSegment


def load_glossary(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Glossary at {path} must be a JSON object of {{src: dst}}")
    return raw


def glossary_hash(glossary: dict[str, str]) -> str:
    canonical = json.dumps(glossary, sort_keys=True, ensure_ascii=False)
    return sha256_text(canonical)[:12]


def _compile_glossary(glossary: dict[str, str]) -> list[tuple[re.Pattern[str], str]]:
    """Compile patterns; longest source first so 'Cessna 172' beats 'Cessna'."""
    items = sorted(glossary.items(), key=lambda kv: len(kv[0]), reverse=True)
    compiled = []
    for src, dst in items:
        # Word-boundary-ish match: surrounded by non-letter or string edges.
        # Tamil has no \b semantics in Python regex; emulate with lookarounds
        # over a permissive "letter or digit" class including Tamil block.
        pattern = re.compile(
            r"(?<![A-Za-z0-9஀-௿])" + re.escape(src) + r"(?![A-Za-z0-9஀-௿])"
        )
        compiled.append((pattern, dst))
    return compiled


def restore_terms(segments: list[AsrSegment], glossary: dict[str, str]) -> list[AsrSegment]:
    """Rewrite Tamil ASR text by substituting glossary keys with canonical terms.

    Mutates and returns the same segments for convenience.
    """
    if not glossary:
        return segments
    compiled = _compile_glossary(glossary)
    for seg in segments:
        text = seg.normalized_text or seg.raw_text
        for pattern, dst in compiled:
            text = pattern.sub(dst, text)
        seg.normalized_text = _normalize_whitespace(text)
    return segments


_WS_RE = re.compile(r"\s+")


def _normalize_whitespace(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def find_missing_terms(card_tamil: str, card_english: str, glossary: dict[str, str]) -> list[str]:
    """Glossary terms present in Tamil but absent from the English card."""
    missing = []
    for src, dst in glossary.items():
        if src in card_tamil and dst not in card_english:
            missing.append(dst)
    return missing
