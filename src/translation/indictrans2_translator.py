from __future__ import annotations

from typing import Any

from .base import Translator


class IndicTrans2Translator(Translator):
    """AI4Bharat IndicTrans2 (1B) Tamil→English translator.

    Uses the official IndicTransToolkit IndicProcessor for script
    normalization and the canonical preprocess→tokenize→generate→decode→
    postprocess pipeline AI4Bharat documents in the model card.

    Why we don't just call AutoTokenizer + model.generate directly:
      - IndicTrans2 expects pre-normalized Tamil (devanagari-style script
        normalization handled by indic-nlp-library, exposed via IndicProcessor).
      - The source language tag is encoded as a token at the start of the
        sequence in a model-specific format. IndicProcessor handles this.
      - Postprocessing fixes detokenization artifacts (e.g. extra spaces
        around punctuation) that the raw decoder output contains.

    Requires:
      - transformers <4.46 (the custom modeling code is not 4.46+ compatible)
      - IndicTransToolkit
      - Accepted gate at https://huggingface.co/ai4bharat/indictrans2-indic-en-1B
    """

    name = "indictrans2"

    def __init__(self, cfg: dict[str, Any]):
        self.model_name = cfg.get("model_name", "ai4bharat/indictrans2-indic-en-1B")
        self.src_lang = cfg.get("src_lang", "tam_Taml")
        self.tgt_lang = cfg.get("tgt_lang", "eng_Latn")
        self.device = cfg.get("device", "cpu")
        self.max_length = int(cfg.get("max_length", 256))
        self.num_beams = int(cfg.get("num_beams", 5))
        self.no_repeat_ngram_size = int(cfg.get("no_repeat_ngram_size", 3))
        self.repetition_penalty = float(cfg.get("repetition_penalty", 1.2))
        self._model = None
        self._tokenizer = None
        self._processor = None
        self._torch = None

    def _ensure_loaded(self) -> None:
        if self._model is not None:
            return
        from transformers import AutoModelForSeq2SeqLM, AutoTokenizer  # type: ignore
        from IndicTransToolkit.processor import IndicProcessor  # type: ignore
        import torch  # type: ignore

        self._tokenizer = AutoTokenizer.from_pretrained(
            self.model_name, trust_remote_code=True
        )
        self._model = AutoModelForSeq2SeqLM.from_pretrained(
            self.model_name,
            trust_remote_code=True,
            torch_dtype=torch.float32,
        ).to(self.device)
        self._model.eval()
        self._processor = IndicProcessor(inference=True)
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
        assert (
            self._tokenizer is not None
            and self._model is not None
            and self._processor is not None
            and self._torch is not None
        )

        batch = self._processor.preprocess_batch(
            [tamil_text],
            src_lang=self.src_lang,
            tgt_lang=self.tgt_lang,
        )

        inputs = self._tokenizer(
            batch,
            truncation=True,
            padding="longest",
            return_tensors="pt",
            return_attention_mask=True,
            max_length=self.max_length,
        ).to(self.device)

        with self._torch.no_grad():
            generated = self._model.generate(
                **inputs,
                use_cache=True,
                min_length=0,
                max_length=self.max_length,
                num_beams=self.num_beams,
                num_return_sequences=1,
                early_stopping=True,
                # Kill degenerate "this worry, this worry, ..." loops that occur
                # when the Tamil source contains a repeated token.
                no_repeat_ngram_size=self.no_repeat_ngram_size,
                repetition_penalty=self.repetition_penalty,
            )

        decoded = self._tokenizer.batch_decode(
            generated,
            skip_special_tokens=True,
            clean_up_tokenization_spaces=True,
        )

        translations = self._processor.postprocess_batch(decoded, lang=self.tgt_lang)
        return translations[0].strip() if translations else ""

    def close(self) -> None:
        self._model = None
        self._tokenizer = None
        self._processor = None
        self._torch = None
