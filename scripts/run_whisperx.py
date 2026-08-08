"""Standalone WhisperX transcription + forced alignment.

Runs in the isolated `.venv-wx` environment (whisperx pins torch 2.8 / transformers
4.57 / pyannote, which would break the main venv's IndicTrans2). Invoked as a
subprocess by the main pipeline; communicates via JSON.

Usage:
    python scripts/run_whisperx.py <audio_wav> <out_json> \
        --model <ct2_dir> --align-model <hf_wav2vec2> [--device cpu] [--batch-size 8]
"""
from __future__ import annotations

import argparse
import json
import sys
import warnings

warnings.filterwarnings("ignore")


def run_native(args) -> int:
    """Silero VAD for speech regions (full coverage) + native HF transformers
    decoding per region (complete word capture, unlike CT2/faster-whisper which
    under-transcribes this fine-tune ~2.5x). Region-level timestamps; downstream
    proportional_resegment handles subtitle card timing.
    """
    import numpy as np
    import torch
    import whisperx
    from transformers import pipeline

    sr = 16000
    audio = whisperx.load_audio(args.audio)
    dur = len(audio) / sr
    print(f"[native] audio {dur:.0f}s; running Silero VAD (onset={args.vad_onset})", file=sys.stderr)

    vad_model, vad_utils = torch.hub.load(
        repo_or_dir="snakers4/silero-vad", model="silero_vad", trust_repo=True, onnx=False
    )
    get_speech_timestamps = vad_utils[0]
    wav = torch.from_numpy(audio)
    ts = get_speech_timestamps(
        wav, vad_model, sampling_rate=sr,
        threshold=args.vad_onset,
        max_speech_duration_s=args.chunk_size,
        min_silence_duration_ms=300,
        speech_pad_ms=200,
    )
    print(f"[native] {len(ts)} speech regions, coverage="
          f"{100*sum(t['end']-t['start'] for t in ts)/len(wav):.0f}%", file=sys.stderr)

    device = args.align_device if args.align_device in ("mps", "cuda") else "cpu"
    print(f"[native] loading {args.hf_model} on {device}", file=sys.stderr)
    asr = pipeline(
        "automatic-speech-recognition", model=args.hf_model, device=device,
        torch_dtype=torch.float32,
    )
    gc = asr.model.generation_config
    prompt_ids = asr.tokenizer.get_decoder_prompt_ids(language=args.language, task="transcribe")
    for obj in (asr.model.generation_config, asr.model.config):
        obj.suppress_tokens = None
        obj.begin_suppress_tokens = None
        obj.forced_decoder_ids = prompt_ids

    chunks = [{"raw": audio[t["start"]:t["end"]].astype(np.float32), "sampling_rate": sr} for t in ts]
    print(f"[native] decoding {len(chunks)} chunks (batch=8)", file=sys.stderr)
    results = asr(chunks, batch_size=8)

    segments = []
    for t, r in zip(ts, results):
        text = (r.get("text") or "").strip()
        if not text:
            continue
        segments.append({
            "start": t["start"] / sr,
            "end": t["end"] / sr,
            "text": text,
            "words": [],
        })

    payload = {"language": args.language, "duration": dur, "segments": segments}
    with open(args.out_json, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    cov = sum(s["end"] - s["start"] for s in segments)
    wc = sum(len(s["text"].split()) for s in segments)
    print(f"[native] wrote {len(segments)} segs, coverage={100*cov/dur:.0f}%, "
          f"{wc} words ({wc/max(dur,1):.2f} w/s)", file=sys.stderr)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("out_json")
    ap.add_argument("--model", required=True, help="CT2 whisper model dir or name")
    ap.add_argument("--align-model", default=None, help="HF wav2vec2 model for 'ta'")
    ap.add_argument("--language", default="ta")
    ap.add_argument("--device", default="cpu", help="transcription device (CT2: cpu/cuda)")
    ap.add_argument("--align-device", default="cpu", help="alignment device (cpu/mps/cuda)")
    ap.add_argument("--compute-type", default="int8")
    ap.add_argument("--batch-size", type=int, default=8)
    ap.add_argument("--initial-prompt", default="")
    ap.add_argument("--vad-onset", type=float, default=0.2, help="silero threshold; lower=more permissive (catches soft speech)")
    ap.add_argument("--vad-offset", type=float, default=0.363)
    ap.add_argument("--chunk-size", type=int, default=30)
    ap.add_argument("--no-align", action="store_true",
                    help="skip wav2vec2 forced alignment (Tamil align models mis-place "
                         "words and collapse coverage; VAD segments are full-coverage)")
    ap.add_argument("--decoder", default="ct2", choices=["ct2", "native"],
                    help="ct2=faster-whisper (fast, under-transcribes this fine-tune); "
                         "native=HF transformers per VAD chunk (complete words, slower)")
    ap.add_argument("--hf-model", default="vasista22/whisper-tamil-large-v2",
                    help="HF model id for native decoder")
    args = ap.parse_args()

    if args.decoder == "native":
        return run_native(args)

    import whisperx

    asr_options = {
        "temperatures": [0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
        "no_repeat_ngram_size": 3,
        "repetition_penalty": 1.1,
        "compression_ratio_threshold": 2.4,
        "log_prob_threshold": -1.0,
        "no_speech_threshold": 0.6,
        "condition_on_previous_text": False,
        "initial_prompt": args.initial_prompt or None,
    }

    print(f"[whisperx] load model {args.model} on {args.device}", file=sys.stderr)
    model = whisperx.load_model(
        args.model,
        device=args.device,
        compute_type=args.compute_type,
        language=args.language,
        vad_method="silero",          # avoids pyannote HF-token requirement
        vad_options={
            "vad_onset": args.vad_onset,
            "vad_offset": args.vad_offset,
            "chunk_size": args.chunk_size,
        },
        asr_options=asr_options,
    )

    audio = whisperx.load_audio(args.audio)
    dur = len(audio) / 16000.0
    print(f"[whisperx] transcribing {dur:.0f}s (batch={args.batch_size})", file=sys.stderr)
    result = model.transcribe(audio, batch_size=args.batch_size, language=args.language)
    segs = result.get("segments", [])
    pre_cov = sum((s.get("end", 0) or 0) - (s.get("start", 0) or 0) for s in segs)
    print(f"[whisperx] {len(segs)} raw segments, pre-align coverage={100*pre_cov/max(dur,1):.0f}%", file=sys.stderr)

    if args.no_align:
        # Tamil wav2vec2 CTC models mis-align this audio: words get crammed early,
        # leaving large empty spans (measured 100% pre-align -> 8-39% post-align).
        # The VAD-bounded transcription segments already give full coverage; the
        # downstream proportional splitter handles subtitle sizing.
        print("[whisperx] alignment disabled; using VAD segments", file=sys.stderr)
        out_segs = segs
    else:
        # Forced alignment -> word-level timestamps.
        print(f"[whisperx] load align model ({args.align_model or 'default for ta'})", file=sys.stderr)
        align_model, metadata = whisperx.load_align_model(
            language_code=args.language, device=args.align_device, model_name=args.align_model
        )
        aligned = whisperx.align(
            segs, align_model, metadata, audio, args.align_device, return_char_alignments=False
        )
        out_segs = aligned.get("segments", segs)

    payload = {
        "language": args.language,
        "duration": dur,
        "segments": [
            {
                "start": float(s.get("start", 0.0)),
                "end": float(s.get("end", 0.0)),
                "text": (s.get("text") or "").strip(),
                "words": [
                    {"word": w.get("word", ""), "start": w.get("start"), "end": w.get("end")}
                    for w in s.get("words", [])
                ],
            }
            for s in out_segs
            if (s.get("text") or "").strip()
        ],
    }
    with open(args.out_json, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    cov = sum(s["end"] - s["start"] for s in payload["segments"])
    print(f"[whisperx] wrote {len(payload['segments'])} segs, coverage={100*cov/dur:.0f}%", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
