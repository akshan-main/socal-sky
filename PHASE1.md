# PHASE1.md

## SOCAL SKY Tamil-to-English Timestamped Subtitle Pipeline

### Goal

Build a local-first pipeline that takes an authorized Tamil video/audio file and generates timestamped English subtitles.

The system should produce:

```text
English SRT
English VTT
English transcript
Tamil SRT
Tamil transcript
Side-by-side review CSV
Machine-readable JSON
```

The main deliverable is **timestamped English subtitles**, not a plain transcript.

---

## Non-goals for Phase 1

Phase 1 will **not** include:

```text
lip-sync
voice dubbing
full web app
multi-user auth
automatic YouTube upload
perfect human-grade translation
```

Those are later phases.

Phase 1 focuses on generating high-quality, reviewable subtitles from Tamil videos.

---

## Primary workflow

```text
Input video/audio
    ↓
Audio extraction and normalization
    ↓
Tamil ASR with timestamps
    ↓
ASR confidence filtering
    ↓
Glossary restoration
    ↓
Subtitle chunking
    ↓
Tamil-to-English translation
    ↓
English subtitle re-segmentation
    ↓
CPS/readability validation
    ↓
SRT/VTT/TXT/CSV/JSON output
```

Vocabulary: **ASR** means Automatic Speech Recognition, which is speech-to-text.

---

## Core design principle

Timestamps must be preserved from the beginning.

Do not generate a plain transcript first and try to add timestamps later.

The source of truth is a timestamped segment JSON.

Example:

```json
{
  "schema_version": "1.0",
  "audio_hash": "sha256_here",
  "segments": [
    {
      "segment_id": "seg_000123_000456_ab12cd",
      "start": 123.45,
      "end": 128.90,
      "tamil_text_raw": "...",
      "tamil_text_normalized": "...",
      "english_text": "...",
      "confidence": {
        "avg_logprob": -0.35,
        "no_speech_prob": 0.02
      },
      "source": {
        "asr_model": "faster-whisper-large-v3",
        "translator": "local_or_llm",
        "merge_strategy": "cps_aware"
      }
    }
  ]
}
```

---

## Data model

The pipeline should separate four different objects:

```text
ASR segments
    Raw timestamped speech segments from faster-whisper.

Subtitle blocks
    Merged Tamil chunks that represent meaningful phrases/sentences.

English cards
    Final English subtitle cards shown to viewers.

Review rows
    Side-by-side rows for human checking.
```

This matters because one Tamil chunk may become multiple English subtitle cards.

### ASR segment

```json
{
  "id": "asr_012300_012890_7f91",
  "start": 123.00,
  "end": 128.90,
  "raw_text": "Tamil text here",
  "normalized_text": "Tamil text here",
  "avg_logprob": -0.34,
  "no_speech_prob": 0.01
}
```

### Subtitle block

```json
{
  "id": "block_012300_013500_a812",
  "start": 123.00,
  "end": 135.00,
  "source_asr_ids": [
    "asr_012300_012890_7f91",
    "asr_012890_013500_b31a"
  ],
  "tamil_text": "Merged Tamil text here"
}
```

### English subtitle card

```json
{
  "id": "card_012300_012850_c91e",
  "start": 123.00,
  "end": 128.50,
  "source_block_id": "block_012300_013500_a812",
  "english_text": "English subtitle line here.",
  "cps": 15.8,
  "split_strategy": "llm_resegment_or_proportional"
}
```

---

## Stable IDs

Do not use simple enumeration as permanent IDs.

Bad:

```json
{
  "segment_id": 1
}
```

Better:

```json
{
  "segment_id": "asr_001245_001920_a7f3"
}
```

Stable IDs should be derived from:

```text
start timestamp
end timestamp
normalized text hash
audio hash
```

This makes reruns easier to compare.

Vocabulary: **idempotent** means "safe to run repeatedly without creating inconsistent output." Stable IDs help make the pipeline idempotent.

---

## Schema versioning

Every JSON output must include:

```json
{
  "schema_version": "1.0"
}
```

This is important because the merger, translator, and subtitle splitter will change over time.

Without schema versioning, old outputs become confusing very quickly.

---

## Recommended Phase 1 model stack

### ASR model

Default:

```text
faster-whisper-large-v3
```

Fallbacks:

```text
faster-whisper-medium
faster-whisper-small
```

Use:

```text
language = "ta"
task = "transcribe"
vad_filter = true
beam_size = 5
```

Do **not** use direct Tamil audio to English translation as the default.

Direct translation is harder to debug.

Preferred:

```text
Tamil audio → Tamil transcript → English translation
```

This gives an audit layer.

Vocabulary: **audit layer** means a checkpoint that lets you inspect where the system made a mistake.

---

## Translator design

The translator should be pluggable.

Do not hard-code one translator.

Use this interface:

```python
class Translator:
    def translate(
        self,
        tamil_text: str,
        previous_context: list[str],
        glossary: dict[str, str],
    ) -> str:
        ...
```

Supported translator modes:

```text
local_indictrans2
local_llm
api_llm_optional
manual_passthrough_for_testing
```

### Default if no API cost is allowed

Use:

```text
local_indictrans2 + glossary restoration + post-translation cleanup
```

This keeps the system fully local.

### Better quality if small API usage is acceptable

Use:

```text
LLM translator with glossary + previous subtitle context
```

For code-mixed aviation Tamil, a good LLM will likely outperform a plain IndicTrans2 setup, especially on phrases like:

```text
intha aircraft-oda landing gear-a paaru
Cessna 172
VFR
FL350
Bangalore tower
180 knots
```

But since the requirement is local/Hugging Face preferred, the Phase 1 implementation should keep APIs optional, not mandatory.

---

## Glossary requirement

Glossary support belongs in Phase 1.

Aviation subtitles will fail without it.

Create:

```text
glossary.json
```

Example:

```json
{
  "செஸ்னா": "Cessna",
  "செஸ்னா 172": "Cessna 172",
  "வி எஃப் ஆர்": "VFR",
  "ஐ எஃப் ஆர்": "IFR",
  "எஃப் எல் 350": "FL350",
  "நாட்ஸ்": "knots",
  "பெங்களூர் டவர்": "Bangalore Tower",
  "landing gear": "landing gear",
  "runway": "runway",
  "taxiway": "taxiway",
  "altitude": "altitude"
}
```

Apply glossary in two places:

```text
1. After ASR, to restore mis-transcribed technical terms.
2. During translation, as do-not-translate canonical terms.
```

### Glossary pass

```text
Tamil ASR text
    ↓
Normalize punctuation/spacing
    ↓
Replace known Tamil phonetic terms with canonical English
    ↓
Translate
```

Example:

```text
Before:
"இந்த செஸ்னா 172 landing gear-ஐ பாருங்க"

After glossary restoration:
"இந்த Cessna 172 landing gear-ஐ பாருங்க"
```

The translator is now much less likely to destroy the important terms.

---

## ASR hallucination filtering

Whisper can hallucinate on:

```text
silence
music
engine noise
long pauses
low-volume speech
intro/outro segments
```

Common hallucinations include generic YouTube phrases like:

```text
thank you for watching
please subscribe
music
```

Add filtering immediately after ASR.

### Required filters

Drop or flag segments when:

```text
no_speech_prob is too high
avg_logprob is too low
text is repeated suspiciously
segment text appears during silence/music
same phrase repeats many times
```

Example thresholds to start with:

```text
drop if no_speech_prob > 0.60 and avg_logprob < -1.0
flag if avg_logprob < -0.8
flag repeated phrase if repeated 3+ times within 60 seconds
```

These thresholds should be tuned against real SOCAL footage.

---

## Subtitle readability constraints

The subtitle splitter must enforce readability, not only formatting.

### Required constraints

```text
Max lines per card: 2
Max characters per line: 42
Min duration: 1.2 seconds
Max duration: 6.0 seconds
Max English CPS: 17
Max Tamil CPS: 20
No overlapping timestamps
No negative durations
No orphan one-word cards unless necessary
```

Vocabulary: **CPS** means characters per second. It measures how fast the viewer has to read.

Example:

```text
40 characters / 2 seconds = 20 CPS
```

That is too fast for comfortable English subtitle reading.

### CPS rule

English subtitle cards should target:

```text
ideal CPS: 12 to 15
max CPS: 17
```

If a subtitle exceeds the CPS limit, the system should:

```text
extend duration if possible
split into multiple cards
compress translation if safe
flag for human review
```

---

## The hard problem: re-timing after translation

Tamil and English do not map word-for-word.

Tamil often uses SOV order:

```text
Subject → Object → Verb
```

English usually uses SVO order:

```text
Subject → Verb → Object
```

So word-level Tamil timestamps cannot directly map to English word order.

This means WhisperX Tamil word timestamps do not automatically solve English subtitle timing.

### Strategy options

Phase 1 should support two re-timing strategies.

---

### Strategy A: translate per subtitle card

```text
Tamil card → English card
```

Pros:

```text
simple
clean timing
easy implementation
```

Cons:

```text
less fluent
context may be lost
pronouns/names may be mistranslated
```

Use for:

```text
fast MVP
low-risk simple narration
```

---

### Strategy B: translate block, then proportional split

```text
Tamil block
    ↓
English paragraph
    ↓
split English into cards by character count and CPS
    ↓
assign timings proportionally across source block duration
```

Pros:

```text
better fluency
fully local possible
simple enough
```

Cons:

```text
some timing drift
English card may appear slightly before/after the matching spoken idea
```

Use for:

```text
Phase 1 default
local-first system
good enough production draft
```

---

### Strategy C: translate block, then LLM re-segment

```text
Tamil block with timestamps
    ↓
English translation
    ↓
LLM creates English subtitle cards with timing hints
    ↓
validate CPS/duration constraints
```

Pros:

```text
best subtitle quality
better segmentation
more natural English
```

Cons:

```text
requires stronger model
more moving parts
may require API or strong local LLM
```

Use for:

```text
Phase 1 optional quality mode
Phase 2 default if quality matters more than strict offline use
```

---

## Recommended Phase 1 re-timing default

Use Strategy B first:

```text
translate block → proportional English split
```

Reason:

```text
works locally
preserves timestamps reasonably
does not require paid API
simpler than LLM re-segmentation
good enough for first client demo
```

But design the data model so Strategy C can be added later without rewriting everything.

---

## Subtitle chunking strategy

Do not blindly merge everything into 8-second chunks.

Use a smarter block builder.

### Inputs

```text
ASR segments
punctuation
pauses
duration
CPS estimate
sentence boundaries
```

### Merge rules

Merge neighboring ASR segments when:

```text
pause < 0.7 seconds
combined duration <= 8 seconds
combined text length is reasonable
sentence appears incomplete
segment is too short alone
```

Do not merge when:

```text
pause > 1.2 seconds
speaker changes
combined duration > 8 seconds
combined text would produce unreadable CPS
topic boundary is obvious
```

---

## Translation context

Each translation call should receive context.

Minimum context:

```text
previous 2 subtitle blocks
current subtitle block
next 1 subtitle block if available
glossary terms
instruction to preserve aviation terms
```

Example instruction:

```text
Translate the current Tamil block into natural English subtitles.
Preserve aviation terms, aircraft names, airport names, numbers, altitudes,
runway names, and units exactly as provided in the glossary.
Do not summarize. Do not add information.
Keep the translation concise enough for subtitles.
```

---

## Punctuation normalization

Normalize Tamil text before translation.

Required cleanup:

```text
remove duplicate spaces
normalize Tamil punctuation
normalize repeated filler words
standardize English code-mixed terms
preserve numbers and units
preserve glossary terms
```

Example:

```text
"180  knots" → "180 knots"
"FL  350" → "FL350"
"run way" → "runway"
```

---

## Output files

For each input video, generate:

```text
outputs/
    video_id.ta.srt
    video_id.en.srt
    video_id.ta.vtt
    video_id.en.vtt
    video_id.ta.txt
    video_id.en.txt
    video_id.review.csv
    video_id.segments.json
    video_id.pipeline.log
```

### Review CSV columns

```csv
card_id,start,end,duration,cps,tamil_text,english_text,flags
```

Example:

```csv
card_001,00:00:12.300,00:00:16.900,4.6,14.2,"Tamil text","English text",""
card_002,00:00:16.900,00:00:18.300,1.4,21.0,"Tamil text","English text","HIGH_CPS"
```

---

## Caching

The pipeline must be resumable.

Do not rerun ASR every time the merge rules change.

Cache every expensive stage.

### Cache keys

Use:

```text
audio_hash
model_name
model_params
step_name
schema_version
glossary_hash
translator_name
translator_params
```

### Cached artifacts

```text
cache/
    audio_hash/
        audio.normalized.wav
        asr.raw.json
        asr.filtered.json
        glossary_restored.json
        blocks.json
        translations.json
        cards.json
```

This makes development survivable.

Vocabulary: **survivable dev loop** means you can iterate without waiting forever each time. Very underrated. Very unsexy. Very necessary.

---

## Evaluation harness

Before building too much, create one ground-truth test clip.

### Test set

Pick:

```text
one 5-minute SOCAL SKY clip
```

Manually create:

```text
correct Tamil transcript
correct English subtitle SRT
correct glossary terms
```

### Compare every pipeline run against this test clip

Metrics:

```text
Tamil ASR WER
English chrF or BLEU-like similarity
Subtitle CPS violations
Number of hallucinated segments
Number of glossary misses
Human eyeball review
```

Do not rely only on vibes.

Vocabulary: **harness** means a repeatable testing setup. In this case, an evaluation harness prevents you from saying "it feels better" when it actually got worse.

---

## Quality flags

Every subtitle card should include flags when something looks risky.

Possible flags:

```text
HIGH_CPS
TOO_SHORT
TOO_LONG
LOW_ASR_CONFIDENCE
GLOSSARY_TERM_MISSING
POSSIBLE_HALLUCINATION
EMPTY_TRANSLATION
OVERLAP
TIMING_DRIFT_RISK
```

These flags go into:

```text
segments.json
review.csv
pipeline.log
```

---

## Phase 1 acceptance criteria

Phase 1 is successful when:

```text
1. User provides an authorized Tamil video/audio file.
2. Pipeline extracts and normalizes audio.
3. Pipeline generates timestamped Tamil ASR segments.
4. Pipeline filters likely hallucinations.
5. Pipeline applies glossary restoration.
6. Pipeline translates Tamil to English.
7. Pipeline creates readable English SRT/VTT files.
8. Pipeline creates side-by-side review CSV.
9. Pipeline caches ASR and translation outputs.
10. Re-running the same input is idempotent.
11. One 5-minute test clip can be evaluated repeatedly.
```

---

## Suggested implementation order

### Step 1: audio extraction

```text
input mp4/mp3/wav
→ normalized mono wav
```

Use:

```text
ffmpeg
16 kHz
mono
```

---

### Step 2: ASR

```text
normalized audio
→ raw Tamil timestamped ASR JSON
```

Use:

```text
faster-whisper-large-v3
```

---

### Step 3: ASR filtering

```text
raw ASR
→ filtered ASR
```

Add:

```text
confidence filtering
no-speech filtering
deduplication
hallucination phrase detection
```

---

### Step 4: glossary restoration

```text
filtered ASR
→ glossary-restored Tamil text
```

Use:

```text
glossary.json
```

---

### Step 5: subtitle block builder

```text
ASR segments
→ subtitle blocks
```

Merge short segments while preserving timestamp ranges.

---

### Step 6: translation

```text
Tamil blocks
→ English block translations
```

Translator should be pluggable.

Default for no API:

```text
local IndicTrans2
```

Optional quality mode:

```text
LLM translator
```

---

### Step 7: re-segmentation

```text
English block translation
→ final English subtitle cards
```

Default:

```text
proportional split with CPS constraints
```

Optional:

```text
LLM re-segmentation
```

---

### Step 8: output writers

Generate:

```text
SRT
VTT
TXT
CSV
JSON
```

---

### Step 9: evaluation harness

Use the 5-minute gold clip.

Track:

```text
ASR quality
translation quality
glossary preservation
CPS violations
hallucination count
```

---

## Recommended repository structure

```text
socal-subtitle-pipeline/
│
├── PHASE1.md
├── README.md
├── requirements.txt
│
├── configs/
│   ├── default.yaml
│   └── glossary.json
│
├── src/
│   ├── main.py
│   ├── audio.py
│   ├── asr.py
│   ├── filters.py
│   ├── glossary.py
│   ├── chunking.py
│   ├── translation/
│   │   ├── base.py
│   │   ├── indictrans2_translator.py
│   │   ├── local_llm_translator.py
│   │   └── api_llm_translator.py
│   ├── retiming.py
│   ├── subtitles.py
│   ├── cache.py
│   ├── evaluation.py
│   └── schemas.py
│
├── data/
│   ├── input/
│   ├── gold/
│   └── samples/
│
├── outputs/
│
└── cache/
```

---

## Recommended config

```yaml
asr:
  model: "large-v3"
  language: "ta"
  task: "transcribe"
  beam_size: 5
  vad_filter: true
  device: "cpu"
  compute_type: "int8"

filtering:
  drop_no_speech_prob_above: 0.60
  flag_avg_logprob_below: -0.80
  drop_avg_logprob_below: -1.00
  dedup_window_seconds: 60
  dedup_max_repeats: 3

subtitles:
  max_lines: 2
  max_chars_per_line: 42
  min_duration_seconds: 1.2
  max_duration_seconds: 6.0
  max_cps_english: 17
  max_cps_tamil: 20

chunking:
  max_block_duration_seconds: 8.0
  merge_pause_below_seconds: 0.7
  hard_split_pause_above_seconds: 1.2

translation:
  mode: "local_indictrans2"
  context_previous_blocks: 2
  context_next_blocks: 1
  preserve_glossary_terms: true

retiming:
  strategy: "proportional_split"
  allow_llm_resegment: false

cache:
  enabled: true
```

---

## One important decision

Because the user previously said **no API cost**, the default should be:

```text
local ASR + local translation + proportional re-timing
```

But architect it like this:

```text
translator = pluggable
retimer = pluggable
```

So if SOCAL later says quality matters more than zero API cost, you can switch to:

```text
LLM translation + LLM re-segmentation
```

without rewriting the whole pipeline.

That is the correct middle ground.

---

## Final recommendation

Build Phase 1 with this default:

```text
Input:
    authorized local video/audio file

ASR:
    faster-whisper-large-v3

Translation:
    pluggable translator
    default local mode first

Glossary:
    required from day one

Re-timing:
    proportional split first
    LLM re-segmentation optional later

Output:
    timestamped English SRT/VTT
    Tamil audit transcript
    side-by-side CSV
    JSON source of truth

Quality:
    CPS constraints
    hallucination filtering
    caching
    5-minute evaluation harness
```
