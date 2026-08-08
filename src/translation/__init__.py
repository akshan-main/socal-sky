from .base import Translator
from .passthrough import PassthroughTranslator

__all__ = ["Translator", "PassthroughTranslator", "build_translator"]


def build_translator(cfg: dict) -> Translator:
    mode = cfg["translation"]["mode"]
    if mode == "passthrough":
        return PassthroughTranslator()
    if mode == "indictrans2":
        from .indictrans2_translator import IndicTrans2Translator
        return IndicTrans2Translator(cfg["translation"]["indictrans2"])
    if mode == "nllb":
        from .nllb_translator import NLLBTranslator
        return NLLBTranslator(cfg["translation"].get("nllb", {}))
    if mode == "llm":
        from .llm_translator import LLMTranslator
        return LLMTranslator(cfg["translation"].get("llm", {}))
    raise ValueError(f"Unknown translator mode: {mode!r}")
