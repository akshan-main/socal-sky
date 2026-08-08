import warnings
warnings.filterwarnings("ignore")
import copy, statistics, time
from pathlib import Path

import yaml

from src import audio as audio_mod

base = yaml.safe_load(open("configs/default.yaml"))
clip = Path("/tmp/asrval/clip.mp3")

CHAINS = {
    "raw_16k":        {"enabled": False},
    "loudnorm_only":  {"enabled": True, "sep": False, "den": False},
    "denoise_only":   {"enabled": True, "sep": False, "den": True},
    "separation_only":{"enabled": True, "sep": True,  "den": False},
    "sep+denoise":    {"enabled": True, "sep": True,  "den": True},
}

_model = None
def asr(path, a):
    global _model
    from faster_whisper import WhisperModel
    if _model is None:
        _model = WhisperModel(a["model"], device=a["device"], compute_type=a["compute_type"])
    segs, _ = _model.transcribe(
        str(path), language=a["language"], task=a["task"], beam_size=a["beam_size"],
        vad_filter=a["vad_filter"], temperature=a["temperature"],
        condition_on_previous_text=a["condition_on_previous_text"],
        compression_ratio_threshold=a["compression_ratio_threshold"],
        log_prob_threshold=a["log_prob_threshold"], no_speech_threshold=a["no_speech_threshold"],
        repetition_penalty=a["repetition_penalty"], no_repeat_ngram_size=a["no_repeat_ngram_size"],
        word_timestamps=True, hallucination_silence_threshold=a["hallucination_silence_threshold"],
        initial_prompt=a["initial_prompt"] or None,
    )
    return [(s.start, s.end, s.avg_logprob, s.no_speech_prob, s.text.strip()) for s in segs]

results = {}
for name, opt in CHAINS.items():
    cfg = copy.deepcopy(base)
    pp = cfg["preprocess"]
    pp["enabled"] = opt["enabled"]
    if opt["enabled"]:
        pp["separation"]["enabled"] = opt["sep"]
        pp["denoise"]["enabled"] = opt["den"]
    out_wav = Path(f"/tmp/asrval/{name}.wav")
    if out_wav.exists():
        out_wav.unlink()
    t0 = time.time()
    audio_mod.preprocess_audio(clip, out_wav, cfg)
    pre_t = time.time() - t0
    segs = asr(out_wav, cfg["asr"])
    results[name] = segs
    mlp = statistics.mean([s[2] for s in segs]) if segs else 0
    print(f"\n##### {name}  (preprocess {pre_t:.1f}s, {len(segs)} segs, mean avg_logprob={mlp:.3f})")
    for st, en, lp, ns, t in segs:
        print(f"[{st:6.1f}-{en:6.1f}] lp={lp:5.2f} | {t}")

print("\n\n===== RANKING (higher avg_logprob = more confident) =====")
ranked = sorted(results.items(), key=lambda kv: -statistics.mean([s[2] for s in kv[1]]) if kv[1] else 0)
for name, segs in ranked:
    mlp = statistics.mean([s[2] for s in segs]) if segs else 0
    print(f"  {name:16s} segs={len(segs):3d} mean_avg_logprob={mlp:.3f}")
