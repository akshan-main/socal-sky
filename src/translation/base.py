from __future__ import annotations

from abc import ABC, abstractmethod


class Translator(ABC):
    """Tamil → English translator interface.

    Implementations should be safe to call sequentially per block. Context
    (previous/next blocks) is provided as plain strings so the implementation
    can include or ignore it as appropriate.
    """

    name: str = "abstract"

    @abstractmethod
    def translate(
        self,
        tamil_text: str,
        previous_context: list[str],
        next_context: list[str],
        glossary: dict[str, str],
    ) -> str:
        ...

    def close(self) -> None:
        """Optional teardown hook for translators that hold model weights."""
        return
