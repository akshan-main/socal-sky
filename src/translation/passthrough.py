from __future__ import annotations

from .base import Translator


class PassthroughTranslator(Translator):
    """Returns the Tamil text unchanged. Useful for pipeline smoke tests
    without loading any translation model."""

    name = "passthrough"

    def translate(
        self,
        tamil_text: str,
        previous_context: list[str],
        next_context: list[str],
        glossary: dict[str, str],
    ) -> str:
        return tamil_text
