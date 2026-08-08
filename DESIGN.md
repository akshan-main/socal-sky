# DESIGN.md — Stage-by-stage rationale

This document explains, for each pipeline stage:

1. **What alternatives were considered.**
2. **Why the chosen approach is correct for this problem.**
3. **Which edge cases the code already handles.**

The reference architecture is in [PHASE1.md](PHASE1.md). The pipeline is
implemented in [src/main.py](src/main.py).

---

## 0. Cross-cutting choice: dataclasses + JSON over an ORM or pickle

**Alternatives considered**

- **Pickle** — fastest to write, but binary, version-fragile, unreadable when
  debugging a 1-hour transcription, and a known code-execution risk if any
  cache file is ever shared.
- **SQLite** (via `sqlite3` or SQLAlchemy) — strong querying and integrity, but
  overkill for what is effectively an append-only artifact log; introduces
  schema migrations as a Phase 2 problem we don't have today.
- **Protobuf / msgpack** — efficient, but requires schema definitions and
  build steps. We are not bandwidth- or storage-constrained.
- **JSON via `dataclasses.asdict`** — human-readable, diff-able, no extra deps,
  trivially round-trips into typed objects. Chosen.

**Why chosen**

The CSV review file is read by humans. The `segments.json` is read by humans
*and* by future versions of this pipeline. Human-readability is the dominating
constraint. JSON is also what every downstream tool (jq, pandas, web review UI)
already speaks.

**Edge cases handled** ([src/schemas.py](src/schemas.py))

- `SCHEMA_VERSION` is stamped into every emitted artifact (`PipelineRun.to_dict`),
  so a future breaking change can be detected at load time.
- Stable IDs are `<type>_<start_centi>_<end_centi>_<short_hash>` — sortable,
  deterministic across re-runs (idempotent), and survive renumbering when the
  merger inserts or removes a block. Avoids the "you re-ran and now `card_42`
  means something completely different" trap.

---

## 1. Audio extraction & normalization

[src/audio.py](src/audio.py)

**Alternatives considered**

- **`librosa.load`** — pure Python wrapper around `soundfile` / `audioread`,
  but doesn't reliably decode arbitrary container formats (mkv, webm/opus, m4a
  with weird metadata) and pulls in NumPy + numba.
- **`pydub`** — convenient, but shells out to ffmpeg anyway, while adding a
  Python dependency.
- **Letting faster-whisper handle decoding internally** — works, but then we
  have no normalized artifact on disk, and the audio hash for caching becomes
  the hash of the *original* (possibly variable-bitrate) file rather than the
  normalized PCM. That breaks reproducibility if the user re-encodes the source.
- **Direct `ffmpeg` subprocess to 16 kHz mono PCM WAV.** Chosen.

**Why chosen**

ffmpeg is the only tool that reliably decodes every container YouTube and
SOCAL hand over (mp4, webm/opus, mkv, m4a). 16 kHz mono PCM is what Whisper
operates on internally; producing it ourselves means a stable on-disk artifact
that we can hash, share, and re-run against.

**Edge cases handled**

- Missing ffmpeg → explicit `AudioError` with install instructions, not a
  cryptic "FileNotFoundError: 'ffmpeg'".
- Output already exists → short-circuit return (the cache layer above is the
  primary mechanism, this is belt-and-braces).
- Paths with spaces / unicode → `subprocess.run` with `list[str]` argv, not a
  shell string, so quoting is impossible to get wrong.
- ffmpeg failure → captured stderr surfaced in the exception, not swallowed.

---

## 2. Content-hash cache

[src/cache.py](src/cache.py)

**Alternatives considered**

- **No cache.** Re-runs the ASR every time someone tweaks the merger. With a
  1-hour video and a 25-minute ASR cost on CPU, this kills the development
  loop within an afternoon.
- **`functools.lru_cache`.** In-memory only; useless across process runs.
- **`joblib.Memory`.** Good library, but pickles by default (binary, unsafe)
  and ties cache identity to function source bytes, which is too aggressive —
  unrelated edits invalidate caches.
- **`diskcache`** — works, but adds a dep and a SQLite file we'd have to
  reason about in version control / debugging.
- **JSON files keyed by `(audio_hash, step, params_hash)`.** Chosen.

**Why chosen**

- **`audio_hash`** is the SHA-256 of the *normalized* WAV, so re-encoding the
  source video doesn't accidentally hit a stale cache.
- **`params_hash`** is a SHA-256 of the canonicalized JSON of the params dict.
  This makes cache invalidation explicit: bump the model, the params hash
  changes, the cache misses, you get a fresh run. No "did it use the new
  config or the old?" guesswork.
- Atomic writes via `tmp + os.replace` — interrupting a run never produces a
  half-written cache file that poisons the next run.

**Edge cases handled**

- Corrupt or partially-written cache file → `try/except` falls back to
  recomputation rather than crashing.
- Cache disabled by config or `--no-cache` flag → the cache becomes a
  passthrough that always recomputes. No code path duplication.
- Step ordering: each stage's params hash includes the *upstream* stages'
  params hashes (`filter_params = {**asr_params, "filtering": ...}`). So
  changing the ASR model correctly invalidates filtering, glossary, blocks,
  translations — not just ASR. This is the part most homemade caches get
  wrong.

---

## 3. ASR (speech-to-text)

[src/asr.py](src/asr.py)

**Alternatives considered**

| Option | Why not |
| --- | --- |
| OpenAI `whisper` (reference PyTorch) | 3–5× slower than CTranslate2; no `int8` quantization; same model quality. |
| `whisper.cpp` | Excellent on Apple Silicon, but Python bindings are a moving target and we lose `avg_logprob` / `no_speech_prob` in some builds — those scores are what powers our hallucination filter. |
| WhisperX | Adds word-level timestamps and speaker diarization, but those help English alignment, which we can't use across SOV→SVO reordering anyway (see §7 Retiming). Defer to Phase 2 when it actually adds value. |
| Azure / Google / AWS speech APIs | Better on some English domains, weaker on conversational Tamil with English code-mixing, ToS issues for redistribution, and they violate the "no API cost" Phase 1 constraint. |
| **faster-whisper (CTranslate2 backend)** | Chosen. |

**Why chosen**

- 4× faster than the reference PyTorch implementation at equal quality.
- Returns `avg_logprob` and `no_speech_prob` per segment — required by the
  hallucination filter in §4. Several alternatives drop these.
- Built-in Silero VAD via `vad_filter=True`. We don't have to wire it ourselves.
- Lazy import: `from faster_whisper import WhisperModel` lives *inside*
  `transcribe()`, so `python -m src.main --help` works on a fresh checkout
  without the ML stack installed. Critical for CI and onboarding.

**Edge cases handled**

- Model not yet downloaded → faster-whisper auto-downloads from HuggingFace on
  first use. We don't intercept or wrap that.
- Low-RAM device → `compute_type: "int8"` in config is the documented setting
  for CPU + 8 GB machines.
- Language drift → we pass `language="ta"` explicitly to prevent Whisper from
  switching to English mid-clip on heavily code-mixed segments (a common
  failure mode that breaks downstream translation).
- `avg_logprob` or `no_speech_prob` missing from a segment (older
  faster-whisper builds) → `getattr(..., 0.0) or 0.0` rather than crashing.
- Text whitespace → stripped before hashing, so the same logical segment gets
  the same stable ID regardless of trailing spaces.

---

## 4. ASR filtering (hallucination + low-confidence + dedup)

[src/filters.py](src/filters.py)

**Alternatives considered**

- **Trust ASR output as-is.** Whisper's well-documented failure modes
  ("thank you for watching", "music", repeated phrase runs on silence) leak
  straight into the SRT. Not acceptable.
- **Threshold on `no_speech_prob` alone.** Misses hallucinations that fall on
  *low* `no_speech_prob` (Whisper is confident there's speech, but it's wrong).
- **Train a classifier** on labeled good/hallucination pairs. Requires labeled
  data we don't have and a model lifecycle we don't want in Phase 1.
- **Multi-stage rule-based filter: confidence drop → phrase blacklist →
  sliding-window dedup, with per-segment flags.** Chosen.

**Why chosen**

Rule-based filtering is transparent ("why was this dropped?" → "REPEATED_PHRASE"),
zero-cost, requires no training data, and is trivially tunable per-show.
Most importantly, the surviving segments still carry *flags* (e.g.
`LOW_ASR_CONFIDENCE`) into the review CSV, so the human reviewer can spot-check
low-confidence regions even when we kept them.

**Specific rules and why**

| Rule | Reason |
| --- | --- |
| Drop when `no_speech_prob > 0.60` AND `avg_logprob < -1.0` | Conjunction, not disjunction — confident-but-quiet speech (low logprob, low `no_speech_prob`) is real; loud-but-nonsense (high `no_speech_prob`, but also low logprob) is the hallucination signature. |
| Drop on exact match against `hallucination_phrases` list | Catches "thank you for watching" / "please subscribe" regardless of confidence — these are training-data contamination and never legitimate Tamil aviation content. |
| Flag (don't drop) when `avg_logprob < -0.8` | Below ideal but not nonsense; surface in CSV for human review. |
| Drop on >3 repeats within a 60-second sliding window | The other Whisper failure mode: the decoder gets stuck and emits the same phrase 20 times. Sliding window means we don't drop *legitimate* repetition spread across the whole video. |

**Edge cases handled**

- Empty / whitespace-only text after normalization → dropped, not crashed.
- Sliding-window dedup uses *segment start* for window inclusion (not segment
  end), so very long segments don't accidentally hide a repeat in the window.
- Flags accumulate (`seg.flags.append(...)`) rather than overwriting — a
  segment can be `LOW_ASR_CONFIDENCE` *and* `REPEATED_PHRASE` simultaneously.
- The dropped-list is returned separately, so the audit log can show what was
  filtered out and why.

**Verified in smoke test** — "thank you for watching" was dropped with
`POSSIBLE_HALLUCINATION` and the 4th `ok ok ok` was dropped with
`REPEATED_PHRASE` while the first 3 were kept.

---

## 5. Glossary restoration

[src/glossary.py](src/glossary.py)

**Alternatives considered**

- **`str.replace` in a loop.** Order-dependent: replacing "Cessna" before
  "Cessna 172" destroys the longer match.
- **NER + entity linking** (spaCy / IndicNLP) — heavy, model-dependent, and
  overkill for a curated 30-term aviation list.
- **Apply only as a translator-prompt "do not translate" instruction.** Fails
  for terms that the ASR mis-transcribed in the first place ("செஸ்னா" →
  needs to become "Cessna" *before* translation sees it).
- **Regex with longest-match-first + Tamil-aware word boundaries.** Chosen.

**Why chosen**

The glossary attacks two failure modes simultaneously:

1. Whisper mis-transcribes English loan words as Tamil phonetics. Restoring
   them before translation gives the translator a clean source.
2. The translator might "translate" canonical English aviation terms into
   awkward back-translations. Pre-canonicalizing prevents this.

Doing it as a pre-translation substitution is the only way to catch both.

**Edge cases handled**

- **Overlapping terms** — patterns are compiled longest-first
  (`sorted(items, key=lambda kv: len(kv[0]), reverse=True)`), so "Cessna 172"
  is matched before "Cessna" and the longer match wins. Verified in smoke test.
- **Word boundaries in Tamil script** — Python's `\b` is ASCII-only and treats
  every Tamil character as a "non-word", which would let `செஸ்னா` match inside
  the middle of an unrelated word. The pattern uses an explicit lookaround over
  the Tamil unicode block (`஀-௿`) plus `A-Za-z0-9` to emulate proper boundaries.
- **Mixed Tamil + English code-switching** — the regex respects both scripts,
  so `landing gear-ஐ` becomes `landing gear-ஐ` (already canonical) without
  matching inside a larger token.
- **Empty glossary** → returns segments unchanged, no work done.
- **Idempotency** — running glossary restoration twice produces the same
  output (`re.sub` of `Cessna` → `Cessna` is a no-op).
- **Whitespace** — collapsed after substitution (`_normalize_whitespace`) so
  patterns that consume surrounding spaces don't leave double-spaces behind.

There's also a `find_missing_terms` helper that lets the reviewer surface
glossary terms that appeared in Tamil but vanished from the English card —
direct support for the `GLOSSARY_TERM_MISSING` flag in PHASE1.md.

---

## 6. Subtitle chunking (block builder)

[src/chunking.py](src/chunking.py)

**Alternatives considered**

- **Fixed N-segment windows** (every 3 ASR segments → 1 block). Mangles
  sentence boundaries.
- **Fixed-duration windows** (every 6 seconds → 1 block). Same problem,
  different units.
- **ML segmenter** (BERT-style sentence boundary detection in Tamil). Adds a
  model, requires training data, and over-engineers a problem that has good
  signal already in the ASR output.
- **Pause + duration + sentence-terminator rules.** Chosen.

**Why chosen**

Spoken Tamil has three very strong "block boundary" signals that come for free
from ASR output:

1. **Inter-segment pause** — large pauses (`>1.2 s`) almost always indicate a
   thought boundary. Whisper's segment boundaries are a noisier proxy for the
   same thing.
2. **Sentence terminators** — `. ? ! । ॥` (Latin + Tamil danda). When a
   segment ends in one *and* the next pause is `>0.7 s`, we have high
   confidence we're at a sentence break.
3. **Block duration ceiling** — even when the speaker doesn't pause, no
   subtitle card should be longer than `max_block_duration_seconds`.

Combining all three is more accurate than any one alone, and the rules are
transparent and tunable.

**Edge cases handled**

- **No segments at all** → returns `[]` immediately, doesn't index into an
  empty list.
- **First segment** — initial `prev_end = None`, so the first segment doesn't
  trigger a pause-based split against nothing.
- **Whitespace-only or empty segment text** → skipped entirely (doesn't
  produce an empty block, doesn't pollute the merge buffer).
- **Sentence-end punctuation with no following pause** → does *not* force a
  split. Speakers run sentences together; we only respect punctuation as a
  *soft* boundary when combined with a real pause.
- **Single very long segment exceeding `max_block_duration`** — gets its own
  block (no merging makes it longer); the downstream retimer flags it as
  `TOO_LONG`. We choose to flag rather than split here because splitting at
  the chunking layer would lose the original ASR segment as the source of
  truth.
- **Stable block IDs** — derived from `(start, end, text_hash)`, so re-running
  with the same input produces the same IDs.

---

## 7. Translation — pluggable interface

[src/translation/](src/translation/) ([base.py](src/translation/base.py),
[passthrough.py](src/translation/passthrough.py),
[indictrans2_translator.py](src/translation/indictrans2_translator.py),
[llm_translator.py](src/translation/llm_translator.py))

**Alternatives considered for the model itself**

| Model | Trade-off |
| --- | --- |
| `Helsinki-NLP/opus-mt-mul-en` | Tiny (~300 MB), but multilingual coverage is shallow; weak on Tamil. |
| Meta NLLB-200 (600M / 1.3B / 3.3B) | Strong, multilingual, but Tamil quality is below IndicTrans2 on the AI4Bharat benchmarks. |
| Meta M2M-100 | Similar to NLLB; superseded. |
| AI4Bharat IndicTrans2 (1B Indic→En) | Purpose-built for Indic→English, best published Tamil→English numbers among open models. Chosen as the local default. |
| GPT-4 / Claude / Gemini APIs | Best quality especially on code-mixed colloquial Tamil, but costs money and Phase 1 mandates "no API cost by default". |
| Google Translate API | Cost, ToS for redistributable subtitles, and quality is below IndicTrans2 on Tamil-EN. |

**Why the *pluggable interface* matters more than the model choice**

The model question is open and will be revisited. Hard-coding any single
backend makes that revisit expensive. The `Translator` abstract base class
([base.py](src/translation/base.py)) is just three methods (`translate`,
`name`, `close`) — small enough that any of the alternatives above can be
slotted in without touching the rest of the pipeline. `build_translator` in
[translation/\_\_init\_\_.py](src/translation/__init__.py) does the wiring.

**Translators shipped**

- **`passthrough`** — copies Tamil into the English column. Looks silly but is
  load-bearing: it lets you exercise every other stage of the pipeline on real
  audio without downloading 4 GB of IndicTrans2 weights. We used it for the
  first real-data smoke test in this very session.
- **`indictrans2`** — AI4Bharat 1B, lazy-loaded so importing the module
  doesn't pull torch.
- **`llm`** — placeholder that raises `NotImplementedError` until the operator
  wires their provider. Deliberate: the spec forbids defaulting to API spend.

**Why the context window**

Each `translate()` call receives `previous_context` (last 2 rendered English
blocks) and `next_context` (next 1 Tamil block). This is what gives the
translator pronoun / referent / tense continuity. Without it, IndicTrans2
treats every sentence in isolation and produces stilted English.

**Edge cases handled**

- Empty Tamil text → IndicTrans2 returns `""` rather than feeding the model an
  empty prompt that produces garbage.
- Tokenizer truncation → `max_length=512` guards against pathological merged
  blocks crashing the model.
- Lazy model load → first `translate()` triggers download; subsequent calls
  reuse. No "model loaded on import" foot-gun.
- `close()` hook → lets the CLI release model weights at the end of the run.
- Translator selection at CLI: `--translator passthrough|indictrans2|llm`
  overrides the config without editing files.

---

## 8. Re-segmentation / re-timing

[src/retiming.py](src/retiming.py)

This is the genuinely hard problem and the place where the original PHASE1
draft was weakest. The interview narrative for this stage is the most
important.

**The core difficulty**

The input is one Tamil block with a `(start, end)` range and one English
paragraph from the translator. The output must be 1+ English subtitle cards
that:

1. Stay within `max_chars_per_line`, `max_lines`, `min_duration`, and
   `max_duration`.
2. Stay under `max_cps_english` (characters per second — the actual
   readability metric).
3. Sum back to the original `(start, end)` range so the audio still lines up.

The wrinkle: Tamil is SOV, English is SVO. There is **no word-level alignment
that survives the translation step**, so we cannot inherit Whisper's word
timestamps for English.

**Alternatives considered**

| Strategy | Verdict |
| --- | --- |
| **A.** Translate each ASR segment independently | Simplest. But IndicTrans2 (and any translator) produces awkward output when fed 1.5-second fragments with no context. Pronouns and tense break. Skipped. |
| **B.** Translate the merged block, then proportionally split the English by character count and assign timestamps within the block's range. | Chosen. |
| **C.** Translate the block, then ask an LLM to re-segment with timing hints. | Best quality, but reintroduces API cost. Implementable later via the pluggable retimer hook — we deliberately picked B for Phase 1 specifically because it leaves C as a drop-in upgrade. |
| **D.** WhisperX forced alignment on the English text against the Tamil audio. | Doesn't work — WhisperX aligns *what was said*, not a translation of it. |

**Why Strategy B is correct for Phase 1**

It is the only strategy that meets all three constraints (constraint
satisfaction, fully local, simple). The timing drift cost is real but
bounded: by construction the start and end of each English card stay within
the source block's range. The worst case is "English card appears half a
second before/after the matching idea" — visible but acceptable, and
documented via the `TIMING_DRIFT_RISK` flag.

**Implementation details and edge cases**

- **Splitting strategy** (`_split_english_into_chunks`) uses a three-tier
  fallback: sentence boundaries → comma boundaries → hard word splits. This
  preserves the most natural break points first; degrades gracefully.
- **Wrapping** (`_wrap_lines`) is greedy word-pack into `max_chars_per_line`
  with `max_lines` cap. If the text overflows the cap, the last line takes
  the rest rather than truncating — better to violate line length than to
  silently drop content.
- **Proportional time assignment** — each chunk's duration is its share of
  total characters times the block duration. Clamped to `[min_duration,
  max_duration]`.
- **Overlap correction** — if `min_duration` clamping causes adjacent cards to
  overlap, we clamp the prior card's end to the next card's start. No card
  ever starts before the previous one ends.
- **Last card snaps to `block.end`** — the cumulative drift from clamping
  doesn't leak into a gap between the last card and the next block.
- **Flag taxonomy** — `HIGH_CPS`, `TOO_SHORT`, `TOO_LONG`, `EMPTY_TRANSLATION`,
  `TIMING_DRIFT_RISK`. Every constraint violation surfaces in the review CSV
  rather than being silently fixed.
- **Empty translation** → produces a single empty card with
  `EMPTY_TRANSLATION` flag at the block's range, so the reviewer can see
  *where* the translator failed and intervene.
- **Block with no commas, no sentences, and one very long sentence** — hard
  word-splits into chunks of `≤ target_chars`. We don't crash and we don't
  emit a 200-char single-line card.
- **CPS metric is computed against the *unwrapped* chunk text length** —
  including the wrap newline doesn't artificially inflate or deflate CPS.

---

## 9. Subtitle writers (SRT / VTT / TXT / CSV / JSON)

[src/subtitles.py](src/subtitles.py)

**Alternatives considered**

- **`pysrt`, `webvtt-py`, `pycaption`** — pulled-in dependencies for ~30 LOC
  of formatting. Each adds a maintenance surface and a version pin we don't
  need.
- **Hand-roll the formats.** Chosen.

**Why chosen**

SRT is `<index>\n<HH:MM:SS,mmm --> HH:MM:SS,mmm>\n<text>\n\n`. VTT is the same
with a `WEBVTT` header and `.` instead of `,`. Writing them by hand is faster
than auditing a library's behavior under our edge cases (we audited ours).

**Edge cases handled**

- **Negative timestamps** clamped to `0` (`_fmt_srt_time` handles it).
- **Rounding** — `int(round(seconds * 1000))` to avoid `int(0.999 * 1000) = 998`
  precision bugs.
- **Encoding** — every writer specifies `encoding="utf-8"` explicitly. No
  surprises on Windows.
- **Embedded commas / newlines / quotes in CSV** — we use the `csv` module,
  not string concatenation; quoting and escaping are correct by construction.
- **Multi-line subtitle text** is preserved in SRT/VTT (where it's legal),
  but flattened to a single space in CSV and TXT (where newlines would break
  row alignment / readability).
- **Empty cards** still get a numbered SRT entry with an empty text line, so
  the indices don't desync from the review CSV.

A `text_attr` parameter lets the same writer emit either the English or Tamil
column without duplicated functions — used to produce the Tamil audit SRT.

---

## 10. Evaluation harness

[src/evaluation.py](src/evaluation.py)

**Alternatives considered**

- **Eyeball only.** Means every change is "it feels better". Unfalsifiable.
- **Full integration test suite with real audio fixtures.** Worth it long-term
  but the dataset doesn't exist yet.
- **One hand-corrected 5-minute "gold" clip + WER + chrF + CPS stats +
  hallucination count.** Chosen.

**Why chosen**

This is the minimum that turns subjective judgement into a number that can
*regress*. WER catches ASR degradations, chrF catches translation
degradations, CPS stats catch retimer regressions, and the hallucination count
catches filter regressions. Each metric maps to a specific stage, so a
regression points at the right code.

**Edge cases handled**

- `jiwer` and `sacrebleu` are imported lazily — if the operator hasn't
  installed them, the score function returns `None` for those metrics
  instead of crashing the whole pipeline.
- SRT and VTT both supported in the parser (the timestamp line regex accepts
  `,` or `.` as the millisecond separator).
- Empty or missing text lines in input SRT → simply skipped.

---

## 11. CLI design

[src/main.py](src/main.py)

**Alternatives considered**

- **`click` or `typer`.** Nice, but the surface area is small enough that
  `argparse` is sufficient and one fewer dependency.
- **Config-file-only (no CLI overrides).** Forces a config edit for every
  one-off run. Chosen against.
- **Subcommands (`socal asr`, `socal translate`, ...).** Premature factoring;
  the pipeline is a single linear flow today.

**Why chosen**

`argparse` + a YAML config + a few targeted overrides (`--translator`,
`--no-cache`, `--output-dir`) covers every actual use case without scope
creep.

**Edge cases handled**

- **Missing input file** → exit 2 with a clear message, not a stack trace.
- **Translator missing its backend deps** → lazy import means it fails *when
  you ask for it*, not at startup, so `--translator passthrough` works on a
  machine without torch installed.
- **Re-runs are idempotent** by virtue of the content-hash cache; deleting
  `cache/<hash>/` is the single documented "force fresh" knob.
- **Logging** is wired through `logging` (not `print`), so `-v` toggles
  DEBUG and operators can redirect or silence it.

---

## What would change in Phase 2

These were *deliberately deferred*, not forgotten:

1. **Strategy C re-segmentation** (LLM-guided card splitting with timing
   hints). Already supported by the pluggable retimer.
2. **WhisperX word-level timestamps** for tighter Tamil card boundaries —
   useful once the translator is good enough that English timing is the
   dominant error.
3. **Speaker diarization** — irrelevant for single-narrator SOCAL videos,
   essential for interview/ATC content.
4. **Web review UI** that consumes `segments.json` directly and writes back
   corrections — at which point the schema versioning we set up in Phase 1
   starts paying for itself.
5. **Eval-set expansion** beyond one 5-minute clip.

Nothing about Phase 1's architecture has to change to add any of these.
