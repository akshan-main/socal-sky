from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .schemas import AsrSegment, make_asr_id


def asr_params(cfg: dict[str, Any]) -> dict[str, Any]:
    """Subset of config that, when changed, should invalidate the ASR cache."""
    asr = cfg["asr"]
    params = {
        "engine": asr.get("engine", "faster-whisper"),
        "model": asr["model"],
        "language": asr["language"],
        "task": asr["task"],
        "beam_size": asr["beam_size"],
        "vad_filter": asr["vad_filter"],
        "compute_type": asr["compute_type"],
        "temperature": asr.get("temperature", [0.0, 0.2, 0.4, 0.6, 0.8, 1.0]),
        "condition_on_previous_text": asr.get("condition_on_previous_text", False),
        "compression_ratio_threshold": asr.get("compression_ratio_threshold", 2.4),
        "log_prob_threshold": asr.get("log_prob_threshold", -1.0),
        "no_speech_threshold": asr.get("no_speech_threshold", 0.6),
        "initial_prompt": asr.get("initial_prompt", ""),
        "hotwords": asr.get("hotwords", ""),
        "repetition_penalty": asr.get("repetition_penalty", 1.0),
        "no_repeat_ngram_size": asr.get("no_repeat_ngram_size", 0),
        "hallucination_silence_threshold": asr.get("hallucination_silence_threshold", 0.0),
        "batched": asr.get("batched", False),
        "batch_size": asr.get("batch_size", 8),
    }
    if params["engine"] == "whisperx":
        wx = asr.get("whisperx", {})
        params["whisperx"] = {
            "align": wx.get("align", False),
            "align_model": wx.get("align_model", ""),
            "vad_onset": wx.get("vad_onset", 0.2),
            "vad_offset": wx.get("vad_offset", 0.363),
            "chunk_size": wx.get("chunk_size", 30),
        }
    if params["engine"] == "native":
        nat = asr.get("native", {})
        params["hf_model"] = asr.get("hf_model", "vasista22/whisper-tamil-large-v2")
        params["native"] = {
            "vad_onset": nat.get("vad_onset", 0.1),
            "max_chunk_s": nat.get("max_chunk_s", 30),
            "batch_size": nat.get("batch_size", 8),
        }
    return params


def transcribe_native(audio_path: Path, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Silero VAD (full-coverage speech regions) + native HuggingFace transformers
    decoding per region.

    The CT2/faster-whisper path under-transcribes this fine-tune (~0.5 w/s vs the
    model's native ~1.3 w/s — it emits EOS early on long chunks). The model's own
    transformers pipeline decodes each VAD region completely. Runs in the main
    venv (transformers 4.45 + torch 2.12), so no subprocess / torchcodec needed.
    """
    import numpy as np
    import torch
    from transformers import pipeline

    from . import audio as audio_mod

    asr_cfg = cfg["asr"]
    nat = asr_cfg.get("native", {})
    sr = 16000
    decoded = audio_mod._ffmpeg_decode(Path(audio_path), sr, 1).reshape(-1).astype(np.float32)
    dur = len(decoded) / sr

    vad_model, vad_utils = torch.hub.load(
        repo_or_dir="snakers4/silero-vad", model="silero_vad", trust_repo=True, onnx=False
    )
    get_speech_timestamps = vad_utils[0]
    ts = get_speech_timestamps(
        torch.from_numpy(decoded), vad_model, sampling_rate=sr,
        threshold=float(nat.get("vad_onset", 0.1)),
        max_speech_duration_s=float(nat.get("max_chunk_s", 30)),
        min_silence_duration_ms=300,
        speech_pad_ms=200,
    )
    if not ts:
        return []

    device = nat.get("device", "mps")
    if device == "mps" and not torch.backends.mps.is_available():
        device = "cpu"
    hf_model = asr_cfg.get("hf_model", "vasista22/whisper-tamil-large-v2")
    asr = pipeline(
        "automatic-speech-recognition", model=hf_model, device=device,
        torch_dtype=torch.float32,
    )
    # vasista22 ships an empty suppress_tokens (breaks newer transformers) and no
    # forced language/task; set the Tamil transcribe prompt explicitly.
    prompt_ids = asr.tokenizer.get_decoder_prompt_ids(language=asr_cfg["language"], task="transcribe")
    for obj in (asr.model.generation_config, asr.model.config):
        obj.suppress_tokens = None
        obj.begin_suppress_tokens = None
        obj.forced_decoder_ids = prompt_ids

    import logging

    log = logging.getLogger("socal")
    bs = int(nat.get("batch_size", 8))
    gen_kwargs = {"suppress_tokens": None, "begin_suppress_tokens": None}

    # Decode in small batches with progress logs and resumable partial saves:
    # runs on this machine keep getting killed (sleep/shutdown), so each batch
    # is persisted and a restart continues from the last completed batch
    # instead of starting over.
    partial_path = Path("outputs/asr_partial.json")
    out: list[dict[str, Any]] = []
    start_chunk = 0
    if partial_path.exists():
        try:
            saved = json.loads(partial_path.read_text(encoding="utf-8"))
            if isinstance(saved, dict) and saved.get("n_chunks") == len(ts):
                out = saved["segments"]
                start_chunk = int(saved["done_chunks"])
                log.info("  native ASR resuming at chunk %d / %d", start_chunk, len(ts))
        except (ValueError, KeyError, OSError):
            pass

    for i in range(start_chunk, len(ts), bs):
        batch_ts = ts[i:i + bs]
        chunks = [{"raw": decoded[t["start"]:t["end"]], "sampling_rate": sr} for t in batch_ts]
        results = asr(chunks, batch_size=bs, generate_kwargs=gen_kwargs)
        for t, r in zip(batch_ts, results):
            text = (r.get("text") or "").strip()
            if not text:
                continue
            out.append({
                "start": t["start"] / sr,
                "end": t["end"] / sr,
                "text": text,
                "avg_logprob": 0.0,
                "no_speech_prob": 0.0,
                "compression_ratio": 0.0,
            })
        done = min(i + bs, len(ts))
        log.info("  native ASR %d / %d chunks", done, len(ts))
        try:
            partial_path.write_text(
                json.dumps({"n_chunks": len(ts), "done_chunks": done, "segments": out},
                           ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            pass
    partial_path.unlink(missing_ok=True)
    return out


def transcribe_whisperx(audio_path: Path, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Transcribe + forced-align via WhisperX in its isolated venv (subprocess).

    WhisperX pins torch/transformers/pyannote versions that conflict with the
    main venv's IndicTrans2, so it lives in `.venv-wx` and we talk to it over a
    JSON file. WhisperX gives VAD-bounded chunks (full coverage, no long-audio
    seek drift) plus wav2vec2 forced alignment (accurate word timestamps).
    """
    asr_cfg = cfg["asr"]
    wx = asr_cfg.get("whisperx", {})
    repo = Path(__file__).resolve().parent.parent
    venv_python = repo / wx.get("venv_python", ".venv-wx/bin/python")
    script = repo / wx.get("script", "scripts/run_whisperx.py")
    if not venv_python.exists():
        raise RuntimeError(f"WhisperX venv python not found: {venv_python}")

    with tempfile.NamedTemporaryFile("r", suffix=".json", delete=False) as tf:
        out_json = Path(tf.name)
    cmd = [
        str(venv_python), str(script), str(audio_path), str(out_json),
        "--model", asr_cfg["model"],
        "--language", asr_cfg["language"],
        "--device", asr_cfg.get("device", "cpu"),
        "--align-device", wx.get("align_device", "cpu"),
        "--compute-type", asr_cfg["compute_type"],
        "--batch-size", str(asr_cfg.get("batch_size", 8)),
        "--vad-onset", str(wx.get("vad_onset", 0.2)),
        "--vad-offset", str(wx.get("vad_offset", 0.363)),
        "--chunk-size", str(wx.get("chunk_size", 30)),
        "--initial-prompt", asr_cfg.get("initial_prompt", "") or "",
    ]
    if wx.get("align_model"):
        cmd += ["--align-model", wx["align_model"]]
    if not wx.get("align", False):
        cmd += ["--no-align"]

    # Ensure ffmpeg (Homebrew) is reachable for whisperx.load_audio.
    env = dict(os.environ)
    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + env.get("PATH", "")
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"WhisperX subprocess failed (exit {proc.returncode}):\n{proc.stderr[-2000:]}"
        )

    data = json.loads(out_json.read_text(encoding="utf-8"))
    out_json.unlink(missing_ok=True)
    out: list[dict[str, Any]] = []
    for s in data.get("segments", []):
        text = (s.get("text") or "").strip()
        if not text:
            continue
        out.append({
            "start": float(s["start"]),
            "end": float(s["end"]),
            "text": text,
            # WhisperX is VAD-gated, so confidence-based filters are not
            # meaningful here; neutral values make them no-ops.
            "avg_logprob": 0.0,
            "no_speech_prob": 0.0,
            "compression_ratio": 0.0,
        })
    return out


def transcribe(audio_path: Path, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Run faster-whisper with hardened decoder params.

    Hardened defaults vs vanilla faster-whisper:
      - `temperature=[0.0..1.0]` fallback: if a segment fails the
        compression/logprob/no_speech thresholds at temperature 0, faster-whisper
        re-decodes it with progressively higher temperature. This is the single
        biggest defense against decoder-loop hallucinations.
      - `condition_on_previous_text=False`: prevents the decoder from carrying
        a previous chunk's broken text into the next chunk's prompt. This is
        what creates the "phrase repeats forever" failure mode.
      - `compression_ratio_threshold=2.4` and `log_prob_threshold=-1.0`: drop
        a generated segment that looks like a repetition loop or has very low
        confidence; combined with temperature fallback, this re-decodes
        instead of emitting garbage.
      - `no_speech_threshold=0.6`: skip generation entirely on
        silence/music-only chunks rather than letting Whisper hallucinate text.
      - `initial_prompt`: in-context biasing — give Whisper a hint about the
        domain so technical/proper-noun tokens get higher prior weight.

    When `asr.engine == "whisperx"`, delegate to the isolated-venv WhisperX path
    (VAD chunking + wav2vec2 forced alignment) instead.
    """
    asr_cfg = cfg["asr"]
    engine = asr_cfg.get("engine", "faster-whisper")
    if engine == "native":
        return transcribe_native(audio_path, cfg)
    if engine == "whisperx":
        return transcribe_whisperx(audio_path, cfg)

    from faster_whisper import WhisperModel  # type: ignore

    model = WhisperModel(
        asr_cfg["model"],
        device=asr_cfg["device"],
        compute_type=asr_cfg["compute_type"],
    )

    initial_prompt = asr_cfg.get("initial_prompt") or None
    hotwords = asr_cfg.get("hotwords") or None
    # faster-whisper ignores hotwords when initial_prompt is set; only pass one.
    if initial_prompt:
        hotwords = None
    hallucination_silence_threshold = asr_cfg.get("hallucination_silence_threshold", 0.0) or None

    common = dict(
        language=asr_cfg["language"],
        task=asr_cfg["task"],
        beam_size=asr_cfg["beam_size"],
        vad_filter=asr_cfg["vad_filter"],
        temperature=asr_cfg.get("temperature", [0.0, 0.2, 0.4, 0.6, 0.8, 1.0]),
        condition_on_previous_text=asr_cfg.get("condition_on_previous_text", False),
        compression_ratio_threshold=asr_cfg.get("compression_ratio_threshold", 2.4),
        log_prob_threshold=asr_cfg.get("log_prob_threshold", -1.0),
        no_speech_threshold=asr_cfg.get("no_speech_threshold", 0.6),
        repetition_penalty=asr_cfg.get("repetition_penalty", 1.0),
        no_repeat_ngram_size=asr_cfg.get("no_repeat_ngram_size", 0),
        # hallucination_silence_threshold only takes effect with word timestamps.
        word_timestamps=bool(hallucination_silence_threshold),
        hallucination_silence_threshold=hallucination_silence_threshold,
        initial_prompt=initial_prompt,
        hotwords=hotwords,
    )

    if asr_cfg.get("batched", False):
        # VAD-chunk the whole file and transcribe each speech region
        # independently. This avoids the long-audio timestamp-seek drift that
        # makes fine-tuned models (which lack reliable timestamp tokens) skip
        # large spans — the cause of the coverage gaps we measured.
        from faster_whisper import BatchedInferencePipeline  # type: ignore

        batched = BatchedInferencePipeline(model=model)
        segments_iter, info = batched.transcribe(
            str(audio_path), batch_size=asr_cfg.get("batch_size", 8), **common
        )
    else:
        segments_iter, info = model.transcribe(str(audio_path), **common)

    out: list[dict[str, Any]] = []
    for seg in segments_iter:
        out.append({
            "start": float(seg.start),
            "end": float(seg.end),
            "text": seg.text.strip(),
            "avg_logprob": float(getattr(seg, "avg_logprob", 0.0) or 0.0),
            "no_speech_prob": float(getattr(seg, "no_speech_prob", 0.0) or 0.0),
            "compression_ratio": float(getattr(seg, "compression_ratio", 0.0) or 0.0),
        })
    return out


def as_asr_segments(raw: list[dict[str, Any]]) -> list[AsrSegment]:
    out: list[AsrSegment] = []
    for seg in raw:
        text = seg["text"]
        out.append(AsrSegment(
            id=make_asr_id(seg["start"], seg["end"], text),
            start=seg["start"],
            end=seg["end"],
            raw_text=text,
            normalized_text=text,
            avg_logprob=seg.get("avg_logprob", 0.0),
            no_speech_prob=seg.get("no_speech_prob", 0.0),
        ))
    return out
