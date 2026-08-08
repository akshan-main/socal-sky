from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import yaml

from . import asr as asr_mod
from . import audio as audio_mod
from . import chunking
from . import filters
from . import glossary as glossary_mod
from . import retiming
from . import subtitles
from .cache import StageCache, sha256_file
from .schemas import (
    SCHEMA_VERSION,
    AsrSegment,
    EnglishCard,
    PipelineRun,
    SubtitleBlock,
)
from .translation import build_translator

log = logging.getLogger("socal")


def load_config(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="socal",
        description="SOCAL SKY Tamil-to-English timestamped subtitle pipeline.",
    )
    p.add_argument("input", type=Path, help="Path to authorized video/audio file.")
    p.add_argument(
        "--config", type=Path, default=Path("configs/default.yaml"),
        help="YAML config path (default: configs/default.yaml).",
    )
    p.add_argument(
        "--glossary", type=Path, default=None,
        help="Override glossary path. Defaults to configs/glossary.json from config.",
    )
    p.add_argument(
        "--translator",
        choices=["passthrough", "indictrans2", "nllb", "llm"],
        default=None,
        help="Override translation.mode from the config.",
    )
    p.add_argument(
        "--output-dir", type=Path, default=None,
        help="Override output.root from the config.",
    )
    p.add_argument(
        "--no-cache", action="store_true",
        help="Disable cache reads/writes (still safe to re-run).",
    )
    p.add_argument("--verbose", "-v", action="store_true")
    return p.parse_args(argv)


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # Keep third-party HTTP libraries quiet even with -v; their DEBUG output
    # drowns out the pipeline's own progress logs during model downloads.
    for noisy in ("httpx", "httpcore", "urllib3", "filelock", "huggingface_hub"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def run(args: argparse.Namespace) -> int:
    _setup_logging(args.verbose)

    if not args.input.exists():
        log.error("Input not found: %s", args.input)
        return 2

    cfg = load_config(args.config)
    if args.translator:
        cfg["translation"]["mode"] = args.translator
    if args.output_dir:
        cfg["output"]["root"] = str(args.output_dir)
    if args.no_cache:
        cfg["cache"]["enabled"] = False

    glossary_path = args.glossary or Path(cfg.get("glossary_path", "configs/glossary.json"))
    glossary = glossary_mod.load_glossary(glossary_path)
    gloss_hash = glossary_mod.glossary_hash(glossary)
    log.info("Loaded glossary: %d terms (hash=%s)", len(glossary), gloss_hash)

    # --- 1. Audio extraction & hashing -----------------------------------
    cache_root = Path(cfg["cache"]["root"])
    output_root = Path(cfg["output"]["root"])
    output_root.mkdir(parents=True, exist_ok=True)

    input_hash = sha256_file(args.input)
    cache = StageCache(cache_root, input_hash, enabled=bool(cfg["cache"]["enabled"]))

    normalized_wav = cache.binary_path("audio.normalized.wav")
    pp = audio_mod.preprocess_params(cfg)
    if pp["enabled"]:
        log.info(
            "Preprocessing audio (separation=%s/%s, denoise=%s) → %s",
            pp["separation_enabled"], pp["separation_model"], pp["denoise_enabled"], normalized_wav,
        )
    else:
        log.info("Extracting normalized audio → %s", normalized_wav)
    audio_mod.preprocess_audio(args.input, normalized_wav, cfg)

    # --- 2. ASR (cached) -------------------------------------------------
    asr_params = {**asr_mod.asr_params(cfg), "preprocess": pp}
    log.info("Running ASR (model=%s, lang=%s)", asr_params["model"], asr_params["language"])
    raw_segments = cache.compute(
        "asr.raw",
        asr_params,
        lambda: asr_mod.transcribe(normalized_wav, cfg),
    )
    asr_segments = asr_mod.as_asr_segments(raw_segments)
    log.info("ASR produced %d segments", len(asr_segments))

    # --- 3. Filter (cached) ----------------------------------------------
    filter_params = {**asr_params, "filtering": cfg["filtering"]}
    filtered_payload = cache.compute(
        "asr.filtered",
        filter_params,
        lambda: _filter_to_dict(asr_segments, cfg),
    )
    kept = [_dict_to_asr(d) for d in filtered_payload["kept"]]
    dropped = [_dict_to_asr(d) for d in filtered_payload["dropped"]]
    log.info("Filter kept %d, dropped %d", len(kept), len(dropped))

    # --- 4. Glossary restoration (cached) --------------------------------
    glossary_params = {"filter_params": filter_params, "glossary_hash": gloss_hash}
    restored_payload = cache.compute(
        "asr.glossary_restored",
        glossary_params,
        lambda: [asdict(s) for s in glossary_mod.restore_terms(kept, glossary)],
    )
    restored = [_dict_to_asr(d) for d in restored_payload]

    # --- 5. Chunking (cached) --------------------------------------------
    chunk_params = {**glossary_params, "chunking": cfg["chunking"]}
    blocks_payload = cache.compute(
        "blocks",
        chunk_params,
        lambda: [asdict(b) for b in chunking.build_blocks(restored, cfg)],
    )
    blocks = [_dict_to_block(d) for d in blocks_payload]
    log.info("Built %d subtitle blocks", len(blocks))

    # --- 6. Translate per block (cached per-block) -----------------------
    translator = build_translator(cfg)
    log.info("Translator: %s", translator.name)
    translation_params = {
        **chunk_params,
        "translator": translator.name,
        "context_previous_blocks": cfg["translation"]["context_previous_blocks"],
        "context_next_blocks": cfg["translation"]["context_next_blocks"],
    }
    translations: list[str] = cache.compute(
        "translations",
        translation_params,
        lambda: _translate_all(blocks, translator, glossary, cfg),
    )

    # --- 7. Re-segment to English cards ----------------------------------
    cards: list[EnglishCard] = []
    for block, english in zip(blocks, translations):
        if cfg["retiming"]["strategy"] == "proportional_split":
            cards.extend(retiming.proportional_resegment(block, english, cfg))
        else:
            raise ValueError(
                f"Unsupported retiming strategy: {cfg['retiming']['strategy']!r}"
            )
    log.info("Built %d English subtitle cards", len(cards))

    # --- 8. Write outputs ------------------------------------------------
    video_id = args.input.stem
    out = output_root

    subtitles.write_srt(cards, out / f"{video_id}.en.srt")
    subtitles.write_vtt(cards, out / f"{video_id}.en.vtt")
    subtitles.write_txt(cards, out / f"{video_id}.en.txt")
    subtitles.write_tamil_srt_from_blocks(blocks, out / f"{video_id}.ta.srt")
    subtitles.write_tamil_vtt_from_blocks(blocks, out / f"{video_id}.ta.vtt")
    subtitles.write_tamil_txt_from_blocks(blocks, out / f"{video_id}.ta.txt")
    subtitles.write_review_csv(cards, out / f"{video_id}.review.csv")

    pipeline_run = PipelineRun(
        schema_version=SCHEMA_VERSION,
        audio_hash=input_hash,
        audio_path=str(args.input),
        asr_model=cfg["asr"]["model"],
        translator=translator.name,
        retiming_strategy=cfg["retiming"]["strategy"],
        glossary_hash=gloss_hash,
        segments=cards,
        blocks=blocks,
        asr_segments=restored,
    )
    subtitles.write_segments_json(pipeline_run, out / f"{video_id}.segments.json")

    translator.close()

    log.info("Outputs written to %s", out)
    log.info(
        "Summary: %d ASR → %d kept → %d blocks → %d English cards",
        len(asr_segments), len(kept), len(blocks), len(cards),
    )
    return 0


def _filter_to_dict(asr_segments: list[AsrSegment], cfg: dict[str, Any]) -> dict[str, Any]:
    kept, dropped = filters.filter_segments(asr_segments, cfg)
    return {
        "kept": [asdict(s) for s in kept],
        "dropped": [asdict(s) for s in dropped],
    }


def _dict_to_asr(d: dict[str, Any]) -> AsrSegment:
    return AsrSegment(
        id=d["id"],
        start=d["start"],
        end=d["end"],
        raw_text=d["raw_text"],
        normalized_text=d["normalized_text"],
        avg_logprob=d["avg_logprob"],
        no_speech_prob=d["no_speech_prob"],
        flags=list(d.get("flags", [])),
    )


def _dict_to_block(d: dict[str, Any]) -> SubtitleBlock:
    return SubtitleBlock(
        id=d["id"],
        start=d["start"],
        end=d["end"],
        source_asr_ids=list(d["source_asr_ids"]),
        tamil_text=d["tamil_text"],
        flags=list(d.get("flags", [])),
    )


def _translate_all(
    blocks: list[SubtitleBlock],
    translator: Any,
    glossary: dict[str, str],
    cfg: dict[str, Any],
) -> list[str]:
    ctx_prev = int(cfg["translation"]["context_previous_blocks"])
    ctx_next = int(cfg["translation"]["context_next_blocks"])
    out: list[str] = []
    rendered: list[str] = []
    for i, b in enumerate(blocks):
        prev = rendered[-ctx_prev:] if ctx_prev else []
        nxt = [blocks[j].tamil_text for j in range(i + 1, min(i + 1 + ctx_next, len(blocks)))]
        english = translator.translate(b.tamil_text, prev, nxt, glossary)
        rendered.append(english)
        out.append(english)
        if (i + 1) % 25 == 0:
            log.info("  translated %d / %d blocks", i + 1, len(blocks))
    return out


def main() -> None:
    sys.exit(run(parse_args()))


if __name__ == "__main__":
    main()
