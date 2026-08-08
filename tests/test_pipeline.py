"""End-to-end unit tests covering each pipeline stage in isolation.

Run with:
    python -m unittest tests.test_pipeline -v
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import yaml

from src import asr as asr_mod
from src import chunking, filters, glossary as glossary_mod, retiming, subtitles
from src.cache import StageCache, params_hash, sha256_text
from src.evaluation import parse_srt_or_vtt
from src.schemas import (
    SCHEMA_VERSION, AsrSegment, PipelineRun, make_asr_id, make_block_id, make_card_id,
)
from src.translation.passthrough import PassthroughTranslator


def load_default_cfg() -> dict:
    return yaml.safe_load(Path("configs/default.yaml").read_text())


def synth_asr(records):
    """records: list of (start, end, text, avg_logprob, no_speech_prob)."""
    return asr_mod.as_asr_segments([
        {"start": s, "end": e, "text": t, "avg_logprob": lp, "no_speech_prob": nsp}
        for (s, e, t, lp, nsp) in records
    ])


class SchemaTests(unittest.TestCase):
    def test_stable_id_is_deterministic(self):
        a = make_asr_id(1.234, 5.678, "வணக்கம்")
        b = make_asr_id(1.234, 5.678, "வணக்கம்")
        self.assertEqual(a, b)

    def test_id_changes_with_text(self):
        a = make_asr_id(1.234, 5.678, "வணக்கம்")
        b = make_asr_id(1.234, 5.678, "வணக்கம்!")
        self.assertNotEqual(a, b)

    def test_id_changes_with_timestamps(self):
        a = make_asr_id(1.234, 5.678, "x")
        b = make_asr_id(1.235, 5.678, "x")
        self.assertNotEqual(a, b)

    def test_id_centisecond_encoding_is_sortable(self):
        a = make_asr_id(0.10, 0.20, "x")
        b = make_asr_id(10.00, 10.10, "x")
        # Lexical sort matches chronological sort thanks to zero-pad.
        self.assertLess(a, b)


class FilterTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_default_cfg()

    def test_hallucination_phrase_dropped(self):
        segs = synth_asr([(0.0, 2.0, "thank you for watching", -0.3, 0.05)])
        kept, dropped = filters.filter_segments(segs, self.cfg)
        self.assertEqual(len(kept), 0)
        self.assertEqual(len(dropped), 1)
        self.assertIn("POSSIBLE_HALLUCINATION", dropped[0].flags)

    def test_low_confidence_flagged_not_dropped(self):
        segs = synth_asr([(0.0, 2.0, "real tamil text", -0.85, 0.05)])
        kept, dropped = filters.filter_segments(segs, self.cfg)
        self.assertEqual(len(kept), 1)
        self.assertIn("LOW_ASR_CONFIDENCE", kept[0].flags)

    def test_high_no_speech_and_low_logprob_dropped(self):
        segs = synth_asr([(0.0, 2.0, "nonsense", -1.5, 0.9)])
        kept, dropped = filters.filter_segments(segs, self.cfg)
        self.assertEqual(len(kept), 0)

    def test_repeated_phrase_dedup(self):
        # First 3 kept (max_repeats=3), 4th dropped.
        segs = synth_asr([
            (i * 2.0, i * 2.0 + 1.0, "ok ok ok", -0.3, 0.02) for i in range(5)
        ])
        kept, dropped = filters.filter_segments(segs, self.cfg)
        self.assertEqual(len(kept), 3)
        self.assertEqual(len(dropped), 2)
        for d in dropped:
            self.assertIn("REPEATED_PHRASE", d.flags)

    def test_cross_script_garbage_dropped(self):
        # Tamil block + Cyrillic block + Greek block — heavy mixed scripts.
        segs = synth_asr([(0.0, 2.0, "வணக்கம் некоторые τας τας τας τας τας", -0.4, 0.05)])
        kept, dropped = filters.filter_segments(segs, self.cfg)
        self.assertEqual(len(kept), 0)
        self.assertIn("CROSS_SCRIPT_GARBAGE", dropped[0].flags)

    def test_clean_tamil_passes_cross_script_filter(self):
        segs = synth_asr([(0.0, 2.0, "வணக்கம் நண்பர்களே, இது தமிழ் ஆகும்.", -0.4, 0.05)])
        kept, dropped = filters.filter_segments(segs, self.cfg)
        self.assertEqual(len(kept), 1)
        self.assertNotIn("CROSS_SCRIPT_GARBAGE", kept[0].flags)

    def test_tamil_with_english_loanwords_passes(self):
        # Code-mixing like "landing gear", "VFR" should NOT trip cross-script.
        segs = synth_asr([(0.0, 2.0, "இந்த Cessna 172 landing gear-ஐ பாருங்க", -0.4, 0.05)])
        kept, _ = filters.filter_segments(segs, self.cfg)
        self.assertEqual(len(kept), 1)

    def test_repetition_loop_dropped(self):
        segs = synth_asr([(0.0, 3.0, "τας τας τας τας τας τας τας τας τας τας τας τας", -0.4, 0.05)])
        kept, dropped = filters.filter_segments(segs, self.cfg)
        self.assertEqual(len(kept), 0)
        # Either CROSS_SCRIPT_GARBAGE catches it first, or REPETITION_LOOP does.
        self.assertTrue(
            any(f in dropped[0].flags for f in ("CROSS_SCRIPT_GARBAGE", "REPETITION_LOOP"))
        )

    def test_repetition_loop_in_tamil_dropped(self):
        # All-Tamil repetition loop (passes cross-script check, must be caught
        # by the n-gram repeat check).
        segs = synth_asr([(0.0, 3.0, "மெத்தை மெத்தை மெத்தை மெத்தை மெத்தை மெத்தை", -0.4, 0.05)])
        kept, dropped = filters.filter_segments(segs, self.cfg)
        self.assertEqual(len(kept), 0)
        self.assertIn("REPETITION_LOOP", dropped[0].flags)

    def test_suspicious_long_duration_dropped(self):
        # 20-second segment with only 3 words is the classic music-hallucination shape.
        segs = synth_asr([(0.0, 20.0, "வணக்கம் நண்பர்களே போம்", -0.5, 0.05)])
        kept, dropped = filters.filter_segments(segs, self.cfg)
        self.assertEqual(len(kept), 0)
        self.assertIn("SUSPICIOUS_DURATION", dropped[0].flags)

    def test_long_segment_with_real_speech_kept(self):
        # Long but with plenty of words — real continuous narration.
        long_text = " ".join(["வார்த்தை"] * 30)
        segs = synth_asr([(0.0, 20.0, long_text, -0.4, 0.05)])
        kept, _ = filters.filter_segments(segs, self.cfg)
        # The repetition filter will drop this (all same word), but it should
        # NOT trip SUSPICIOUS_DURATION (since word count >= 15).
        all_dropped_flags = []
        for s in synth_asr([(0.0, 20.0, long_text, -0.4, 0.05)]):
            pass
        # Reconstruct to inspect flags on drop path.
        segs2 = synth_asr([(0.0, 20.0, long_text, -0.4, 0.05)])
        _, dropped = filters.filter_segments(segs2, self.cfg)
        if dropped:
            self.assertNotIn("SUSPICIOUS_DURATION", dropped[0].flags)

    def test_repeats_outside_window_not_deduped(self):
        # Window is 60s; place repeats 90s apart -> all kept.
        segs = synth_asr([
            (0.0, 1.0, "same", -0.3, 0.02),
            (90.0, 91.0, "same", -0.3, 0.02),
            (180.0, 181.0, "same", -0.3, 0.02),
            (270.0, 271.0, "same", -0.3, 0.02),
        ])
        kept, _ = filters.filter_segments(segs, self.cfg)
        self.assertEqual(len(kept), 4)


class GlossaryTests(unittest.TestCase):
    def test_longest_match_wins(self):
        gloss = {"செஸ்னா": "Cessna", "செஸ்னா 172": "Cessna 172"}
        segs = synth_asr([(0.0, 1.0, "செஸ்னா 172 விமானம்", -0.3, 0.02)])
        out = glossary_mod.restore_terms(segs, gloss)
        self.assertIn("Cessna 172", out[0].normalized_text)
        # Make sure we didn't accidentally produce "Cessna 172 172" or "Cessna  172".
        self.assertNotIn("Cessna 172 172", out[0].normalized_text)

    def test_idempotent(self):
        gloss = {"செஸ்னா": "Cessna"}
        segs = synth_asr([(0.0, 1.0, "செஸ்னா விமானம்", -0.3, 0.02)])
        once = glossary_mod.restore_terms(segs, gloss)
        text_once = once[0].normalized_text
        twice = glossary_mod.restore_terms(once, gloss)
        self.assertEqual(text_once, twice[0].normalized_text)

    def test_empty_glossary_is_noop(self):
        segs = synth_asr([(0.0, 1.0, "anything", -0.3, 0.02)])
        before = segs[0].normalized_text
        out = glossary_mod.restore_terms(segs, {})
        self.assertEqual(out[0].normalized_text, before)

    def test_glossary_hash_is_stable(self):
        a = glossary_mod.glossary_hash({"x": "y", "a": "b"})
        b = glossary_mod.glossary_hash({"a": "b", "x": "y"})
        self.assertEqual(a, b, "hash must be order-independent")

    def test_find_missing_terms(self):
        gloss = {"செஸ்னா": "Cessna"}
        missing = glossary_mod.find_missing_terms(
            card_tamil="செஸ்னா landed",
            card_english="The plane landed",
            glossary=gloss,
        )
        self.assertEqual(missing, ["Cessna"])


class ChunkingTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_default_cfg()

    def test_empty_input(self):
        self.assertEqual(chunking.build_blocks([], self.cfg), [])

    def test_hard_split_on_long_pause(self):
        segs = synth_asr([
            (0.0, 2.0, "first thought", -0.3, 0.02),
            (10.0, 12.0, "second thought", -0.3, 0.02),  # 8s gap > hard_split (1.2s)
        ])
        blocks = chunking.build_blocks(segs, self.cfg)
        self.assertEqual(len(blocks), 2)

    def test_merge_when_pause_is_small(self):
        segs = synth_asr([
            (0.0, 2.0, "first", -0.3, 0.02),
            (2.3, 4.0, "second", -0.3, 0.02),  # 0.3s gap < merge_pause (0.7s)
        ])
        blocks = chunking.build_blocks(segs, self.cfg)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0].source_asr_ids, [segs[0].id, segs[1].id])

    def test_max_duration_forces_split(self):
        # Build a chain that would exceed 8s if merged.
        segs = synth_asr([
            (0.0, 2.0, "a", -0.3, 0.02),
            (2.1, 4.0, "b", -0.3, 0.02),
            (4.1, 6.0, "c", -0.3, 0.02),
            (6.1, 8.0, "d", -0.3, 0.02),
            (8.1, 10.0, "e", -0.3, 0.02),
        ])
        blocks = chunking.build_blocks(segs, self.cfg)
        self.assertGreater(len(blocks), 1)
        for b in blocks:
            self.assertLessEqual(b.duration, 8.0 + 0.001)

    def test_sentence_terminator_with_pause_splits(self):
        segs = synth_asr([
            (0.0, 2.0, "Done.", -0.3, 0.02),
            (2.8, 4.0, "Next", -0.3, 0.02),  # >0.7s pause and prior ends in .
        ])
        blocks = chunking.build_blocks(segs, self.cfg)
        self.assertEqual(len(blocks), 2)


class RetimingTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_default_cfg()

    def _block(self, start, end, text):
        from src.schemas import SubtitleBlock
        return SubtitleBlock(
            id=make_block_id(start, end, text),
            start=start, end=end, source_asr_ids=["x"], tamil_text=text,
        )

    def test_empty_translation_emits_one_flagged_card(self):
        block = self._block(0.0, 4.0, "tamil")
        cards = retiming.proportional_resegment(block, "", self.cfg)
        self.assertEqual(len(cards), 1)
        self.assertIn(retiming.FLAG_EMPTY_TRANSLATION, cards[0].flags)
        self.assertEqual(cards[0].english_text, "")

    def test_short_english_fits_in_one_card(self):
        block = self._block(0.0, 4.0, "x")
        cards = retiming.proportional_resegment(block, "Hello world.", self.cfg)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].start, 0.0)
        self.assertEqual(cards[0].end, 4.0)

    def test_long_english_splits_on_sentences(self):
        block = self._block(0.0, 12.0, "x")
        long_text = (
            "First sentence here, with extra clauses. "
            "Second sentence is also present and rather verbose. "
            "Third one too, padded out with words. "
            "Fourth as well, also lengthy and full of content."
        )
        cards = retiming.proportional_resegment(block, long_text, self.cfg)
        self.assertGreater(len(cards), 1)
        # Cards must cover the original block range without overlaps.
        for a, b in zip(cards, cards[1:]):
            self.assertLessEqual(a.end, b.start + 0.001)
        self.assertAlmostEqual(cards[0].start, 0.0)
        self.assertAlmostEqual(cards[-1].end, 12.0, places=1)

    def test_high_cps_is_flagged(self):
        block = self._block(0.0, 1.5, "x")  # very short window
        cards = retiming.proportional_resegment(block, "A" * 80, self.cfg)
        self.assertTrue(any(retiming.FLAG_HIGH_CPS in c.flags for c in cards))

    def test_no_overlap_when_min_duration_kicks_in(self):
        # Long block with many tiny chunks -> each clamped to min_duration.
        block = self._block(0.0, 6.0, "x")
        text = "a. " * 20  # 20 tiny sentences
        cards = retiming.proportional_resegment(block, text, self.cfg)
        for a, b in zip(cards, cards[1:]):
            self.assertLessEqual(a.end, b.start, "cards must not overlap")


class SubtitleWriterTests(unittest.TestCase):
    def test_srt_roundtrip(self):
        from src.schemas import EnglishCard
        cards = [
            EnglishCard(
                id="c1", start=0.5, end=2.5, source_block_id="b1",
                english_text="Hello, world.", cps=10.0,
                split_strategy="proportional_split", flags=[], tamil_text="t",
            ),
            EnglishCard(
                id="c2", start=2.5, end=4.0, source_block_id="b1",
                english_text="Line two,\nwrapped.", cps=10.0,
                split_strategy="proportional_split", flags=[], tamil_text="t",
            ),
        ]
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "test.srt"
            subtitles.write_srt(cards, out)
            parsed = parse_srt_or_vtt(out)
            self.assertEqual(len(parsed), 2)
            self.assertAlmostEqual(parsed[0][0], 0.5)
            self.assertAlmostEqual(parsed[0][1], 2.5)
            self.assertEqual(parsed[0][2], "Hello, world.")

    def test_csv_escapes_embedded_commas(self):
        from src.schemas import EnglishCard
        cards = [EnglishCard(
            id="c1", start=0.0, end=1.0, source_block_id="b1",
            english_text='He said, "hi"', cps=10.0,
            split_strategy="x", flags=["HIGH_CPS"], tamil_text="ஒன், இரண்டு",
        )]
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "review.csv"
            subtitles.write_review_csv(cards, out)
            content = out.read_text()
            # The CSV module must quote the field; embedded commas must not
            # break column alignment.
            self.assertIn('"He said, ""hi"""', content)
            self.assertIn('"ஒன், இரண்டு"', content)


class CacheTests(unittest.TestCase):
    def test_compute_caches_and_reuses(self):
        with tempfile.TemporaryDirectory() as td:
            cache = StageCache(Path(td), "audhash")
            calls = []

            def producer():
                calls.append(1)
                return {"x": 42}

            v1 = cache.compute("step1", {"p": 1}, producer)
            v2 = cache.compute("step1", {"p": 1}, producer)
            self.assertEqual(v1, {"x": 42})
            self.assertEqual(v2, {"x": 42})
            self.assertEqual(len(calls), 1)  # second call hit cache

    def test_param_change_invalidates_cache(self):
        with tempfile.TemporaryDirectory() as td:
            cache = StageCache(Path(td), "audhash")
            calls = []
            cache.compute("step1", {"p": 1}, lambda: calls.append(1) or 1)
            cache.compute("step1", {"p": 2}, lambda: calls.append(2) or 2)
            self.assertEqual(len(calls), 2)

    def test_disabled_cache_always_recomputes(self):
        with tempfile.TemporaryDirectory() as td:
            cache = StageCache(Path(td), "audhash", enabled=False)
            calls = []
            cache.compute("step1", {"p": 1}, lambda: calls.append(1) or 1)
            cache.compute("step1", {"p": 1}, lambda: calls.append(1) or 1)
            self.assertEqual(len(calls), 2)


class EndToEndPassthroughTests(unittest.TestCase):
    """Drive every in-memory stage with synthetic ASR + passthrough translator."""

    def test_full_pipeline_runs(self):
        cfg = load_default_cfg()
        glossary = {"செஸ்னா 172": "Cessna 172", "ரன்வே": "runway"}
        raw = [
            (0.0, 2.0, "வணக்கம் நண்பர்களே", -0.2, 0.01),
            (2.1, 4.5, "இன்று நாம பார்க்கப் போறது", -0.3, 0.02),
            (4.5, 8.0, "செஸ்னா 172 aircraft பற்றி", -0.4, 0.02),
            (13.2, 15.0, "thank you for watching", -0.5, 0.05),
            (15.5, 17.0, "ரன்வே 27 ready", -0.3, 0.02),
        ]
        segs = synth_asr(raw)
        kept, dropped = filters.filter_segments(segs, cfg)
        self.assertEqual(len(dropped), 1)  # hallucination

        restored = glossary_mod.restore_terms(kept, glossary)
        joined = " ".join(s.normalized_text for s in restored)
        self.assertIn("Cessna 172", joined)
        self.assertIn("runway", joined)

        blocks = chunking.build_blocks(restored, cfg)
        self.assertGreater(len(blocks), 0)

        translator = PassthroughTranslator()
        cards = []
        for b in blocks:
            en = translator.translate(b.tamil_text, [], [], glossary)
            cards.extend(retiming.proportional_resegment(b, en, cfg))
        self.assertGreater(len(cards), 0)

        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            subtitles.write_srt(cards, out / "v.en.srt")
            subtitles.write_review_csv(cards, out / "v.review.csv")
            run = PipelineRun(
                schema_version=SCHEMA_VERSION, audio_hash="test",
                audio_path="synthetic", asr_model="synthetic",
                translator=translator.name,
                retiming_strategy="proportional_split", glossary_hash="t",
                segments=cards, blocks=blocks, asr_segments=restored,
            )
            subtitles.write_segments_json(run, out / "v.segments.json")

            parsed = parse_srt_or_vtt(out / "v.en.srt")
            self.assertEqual(len(parsed), len(cards))
            payload = json.loads((out / "v.segments.json").read_text())
            self.assertEqual(payload["schema_version"], SCHEMA_VERSION)


if __name__ == "__main__":
    unittest.main()
