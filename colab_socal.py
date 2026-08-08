# =============================================================================
# Tamil -> English subtitles — self-contained Google Colab pipeline.
#
# HOW TO RUN:
#   1. colab.research.google.com -> New notebook
#   2. Runtime -> Change runtime type -> T4 GPU
#   3. (optional) paste a YouTube link into URL below
#   4. Paste this whole file into ONE cell and run.
#      - URL set   -> downloads that video's audio
#      - URL empty -> prompts you to upload an audio/video file
#   5. It produces + downloads subtitles.srt
#
# Pipeline: ffmpeg normalise -> Silero VAD (full coverage) -> Tamil Whisper
# (native decode, complete words) -> IndicTrans2 translation -> clean SRT.
# =============================================================================

URL = ""   # <-- paste a YouTube link here, or leave "" to upload a file

# ---- deps (hf_transfer must be enabled before transformers is imported) ----
import subprocess, sys, os
subprocess.run([sys.executable, "-m", "pip", "-q", "install", "hf_transfer",
                "transformers==4.45.2", "sentencepiece", "IndicTransToolkit",
                "silero-vad", "srt", "yt-dlp"], check=True)
os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "1"   # 10-50x faster model downloads

import torch, numpy as np, wave
from pathlib import Path

DEVICE = "cuda" if torch.cuda.is_available() else "cpu"
print("device:", DEVICE)

# ---- 1. get audio: YouTube link (fallback to upload) -> normalised wav ----
# ffmpeg below converts ANY container (mp4/mkv/mp3/wav/...) so no manual convert.
SRC = None
if URL:
    try:
        subprocess.run(["yt-dlp", "-f", "bestaudio", "-x", "--audio-format", "mp3",
                        "-o", "src.%(ext)s", URL], check=True)
        SRC = "src.mp3"
    except subprocess.CalledProcessError:
        print("YouTube download failed (age/region-gated or blocked). "
              "Upload the video/audio manually instead (mp4 or mp3):")
if SRC is None:
    from google.colab import files
    SRC = list(files.upload())[0]
print("source:", SRC)

WAV = "audio16k.wav"
subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", SRC, "-vn",
                "-af", "loudnorm=I=-16:TP=-1.5:LRA=11,highpass=f=70",
                "-ar", "16000", "-ac", "1", "-acodec", "pcm_s16le", WAV], check=True)
with wave.open(WAV) as w:
    audio = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768.0
SR = 16000
print(f"duration: {len(audio)/SR:.0f}s")

# ---- 2. Silero VAD -> speech regions (low threshold catches soft speech) ----
from silero_vad import load_silero_vad, get_speech_timestamps
vad = load_silero_vad()
ts = get_speech_timestamps(torch.from_numpy(audio), vad, sampling_rate=SR,
                           threshold=0.1, max_speech_duration_s=30,
                           min_silence_duration_ms=300, speech_pad_ms=200)
print(f"{len(ts)} speech regions, coverage={100*sum(t['end']-t['start'] for t in ts)/len(audio):.0f}%")

# ---- 3. Tamil Whisper decode per region (fp16, batched, with progress) ----
from transformers import pipeline
asr = pipeline("automatic-speech-recognition",
               model="vasista22/whisper-tamil-large-v2",
               device=0 if DEVICE == "cuda" else -1, torch_dtype=torch.float32)
# vasista22 ships an empty suppress_tokens + no forced language; fix both.
pids = asr.tokenizer.get_decoder_prompt_ids(language="ta", task="transcribe")
for obj in (asr.model.generation_config, asr.model.config):
    obj.suppress_tokens = None
    obj.begin_suppress_tokens = None
    obj.forced_decoder_ids = pids
if DEVICE == "cuda":
    asr.model.half()  # fp16: ~2x faster, half the memory

chunks = [{"raw": audio[t["start"]:t["end"]], "sampling_rate": SR} for t in ts]
segs, B = [], 16
for i in range(0, len(chunks), B):
    res = asr(chunks[i:i+B], batch_size=B,
              generate_kwargs={"suppress_tokens": None, "begin_suppress_tokens": None})
    for t, r in zip(ts[i:i+B], res):
        txt = (r["text"] or "").strip()
        if txt:
            segs.append({"start": t["start"]/SR, "end": t["end"]/SR, "ta": txt})
    print(f"  decoded {min(i+B, len(chunks))}/{len(chunks)} regions", flush=True)
wc = sum(len(s["ta"].split()) for s in segs)
print(f"{len(segs)} segments, {wc} words ({wc/(len(audio)/SR):.2f} w/s)")

# ---- 4. glossary (OPTIONAL) — leave empty for general use. ----
# IndicTrans2 transliterates proper nouns on its own; only add entries here if a
# specific term keeps coming out inconsistently and you want to pin its spelling.
GLOSS = {}   # e.g. {"ஜீவகாந்தம்": "Jeeva Kantham"}
for s in segs:
    for k, v in sorted(GLOSS.items(), key=lambda kv: -len(kv[0])):
        s["ta"] = s["ta"].replace(k, v)

# ---- 5. IndicTrans2 translation (repetition guard on) ----
from transformers import AutoModelForSeq2SeqLM, AutoTokenizer
from IndicTransToolkit.processor import IndicProcessor
ip = IndicProcessor(inference=True)
tk = AutoTokenizer.from_pretrained("ai4bharat/indictrans2-indic-en-1B", trust_remote_code=True)
mdl = AutoModelForSeq2SeqLM.from_pretrained("ai4bharat/indictrans2-indic-en-1B",
                                            trust_remote_code=True).to(DEVICE)
texts, en = [s["ta"] for s in segs], []
for i in range(0, len(texts), B):
    batch = ip.preprocess_batch(texts[i:i+B], src_lang="tam_Taml", tgt_lang="eng_Latn")
    enc = tk(batch, truncation=True, padding="longest", return_tensors="pt",
             max_length=256).to(DEVICE)
    with torch.no_grad():
        g = mdl.generate(**enc, num_beams=5, max_length=256, min_length=0,
                         no_repeat_ngram_size=3, repetition_penalty=1.2, early_stopping=True)
    en += ip.postprocess_batch(tk.batch_decode(g, skip_special_tokens=True), lang="eng_Latn")
for s, e in zip(segs, en):
    s["en"] = e

# ---- 6. SRT: drop non-speech hallucinations, cap every card at 6s ----
import srt as srtlib
from datetime import timedelta

BLACK = ("soundbite", "sellur raju")   # Whisper's news/politician hallucinations on music
def junk(text, dur):
    t = text.strip().lower()
    if any(b in t for b in BLACK):
        return True
    if len(text.split()) <= 2 and dur > 6:   # short text over a long region = music/silence
        return True
    return t in ("it is", "ahhh", "ahh", "papa", "seconds")

def cards_of(text, start, end, max_s=6.0, max_c=84):
    words, cards, cur = text.split(), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > max_c:
            cards.append(cur); cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        cards.append(cur)
    step = min(max_s, (end - start) / max(len(cards), 1))   # cap 6s, leave gaps not stretch
    return [(start + i*step, start + (i+1)*step, c) for i, c in enumerate(cards)]

subs, idx, dropped = [], 1, 0
for s in segs:
    if junk(s["en"], s["end"] - s["start"]):
        dropped += 1
        continue
    for a, b, c in cards_of(s["en"], s["start"], s["end"]):
        subs.append(srtlib.Subtitle(index=idx, start=timedelta(seconds=a),
                                     end=timedelta(seconds=b), content=c))
        idx += 1
Path("subtitles.srt").write_text(srtlib.compose(subs), encoding="utf-8")
print(f"dropped {dropped} junk cards, wrote subtitles.srt ({len(subs)} cards)")

try:
    from google.colab import files
    files.download("subtitles.srt")
except Exception:
    pass   # not on Colab -> file just stays on disk
