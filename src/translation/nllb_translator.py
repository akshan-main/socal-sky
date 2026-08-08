from __future__ import annotations

from typing import Any

from .base import Translator


class NLLBTranslator(Translator):
    """Meta NLLB-200 multilingual translator (Tamil → English).

    Reasons we keep this around even with IndicTrans2 in the codebase:
      - NLLB ships standard transformers MarianMT-style classes, so it
        survives transformers version bumps without needing custom-code
        patches the way IndicTrans2 does.
      - Not gated on Hugging Face — no auth dance.
      - Distilled 600M variant is the lightest model that still produces
        usable Tamil→English; bigger variants exist if quality matters more
        than VRAM.
    """

    name = "nllb"

    def __init__(self, cfg: dict[str, Any]):
        self.model_name = cfg.get("model_name", "facebook/nllb-200-distilled-600M")
        self.src_lang = cfg.get("src_lang", "tam_Taml")
        self.tgt_lang = cfg.get("tgt_lang", "eng_Latn")
        self.device = cfg.get("device", "cpu")
        self.max_length = int(cfg.get("max_length", 512))
        self.num_beams = int(cfg.get("num_beams", 5))
        self._model = None
        self._tokenizer = None
        self._torch = None

    def _ensure_loaded(self) -> None:
        if self._model is not None:
            return
        from transformers import AutoModelForSeq2SeqLM, AutoTokenizer  # type: ignore
        import torch  # type: ignore

        self._tokenizer = AutoTokenizer.from_pretrained(
            self.model_name, src_lang=self.src_lang
        )
        self._model = AutoModelForSeq2SeqLM.from_pretrained(self.model_name).to(self.device)
        self._model.eval()
        self._torch = torch

    def translate(
        self,
        tamil_text: str,
        previous_context: list[str],
        next_context: list[str],
        glossary: dict[str, str],
    ) -> str:
        if not tamil_text.strip():
            return ""
        self._ensure_loaded()
        assert self._tokenizer is not None and self._model is not None and self._torch is not None

        inputs = self._tokenizer(
            tamil_text,
            return_tensors="pt",
            truncation=True,
            max_length=self.max_length,
        ).to(self.device)

        # NLLB uses a forced BOS token to select the target language.
        forced_bos = self._tokenizer.convert_tokens_to_ids(self.tgt_lang)

        with self._torch.no_grad():
            generated = self._model.generate(
                **inputs,
                forced_bos_token_id=forced_bos,
                max_length=self.max_length,
                num_beams=self.num_beams,
                early_stopping=True,
            )

        decoded = self._tokenizer.batch_decode(
            generated, skip_special_tokens=True, clean_up_tokenization_spaces=True
        )
        return decoded[0].strip() if decoded else ""

    def close(self) -> None:
        self._model = None
        self._tokenizer = None
        self._torch = None
