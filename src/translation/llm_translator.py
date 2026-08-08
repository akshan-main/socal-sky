from __future__ import annotations

from typing import Any

from .base import Translator


class LLMTranslator(Translator):
    """Placeholder for an external LLM API translator.

    Deliberately raises on use until the operator opts in by configuring an API
    key and provider, per the "no API cost by default" constraint in PHASE1.md.
    Wire up your provider of choice (Anthropic, OpenAI, etc.) here.
    """

    name = "llm"

    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg

    def translate(
        self,
        tamil_text: str,
        previous_context: list[str],
        next_context: list[str],
        glossary: dict[str, str],
    ) -> str:
        raise NotImplementedError(
            "LLM translator is intentionally disabled. Implement against your "
            "provider of choice and set translation.mode: llm in the config."
        )
