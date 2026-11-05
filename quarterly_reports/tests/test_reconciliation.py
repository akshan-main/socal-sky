"""Reference/source reconciliation checks use synthetic fixtures only."""

import csv
import hashlib
from pathlib import Path
import tempfile
import unittest
import zipfile
from xml.sax.saxutils import escape

from engine import aggregate_file
from reconciliation import TOPICS, format_reconciliation_text, read_reference, reconcile


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.mapping = {"columns": {name: name for name in ("date", "zone", "center", "activity", "participants", "sessions")}, "zone_map": {}, "activity_map": {"Agna / Shanthi / Thuriyam Initiations": "Initiations"}}

    def tearDown(self):
        self.temporary.cleanup()

    def source(self, rows):
        path = self.root / "synthetic.csv"
        with path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow([*self.mapping["columns"].values(), "Timestamp"])
            writer.writerows(rows)
        return path

    def reference(self, counts=None, remarks=None, footer="Last updated: 21-Oct, 2026", footer_paragraphs=None):
        counts, remarks = counts or {}, remarks or {}
        rows = [["#", "Centers & Courses", "Zones", "", "", "Total", "Remarks"], ["", "", "East/US", "West/US", "Canada", "", ""]]
        labels = ["Foundation course", "Initiations", "Introspection – 1", "Introspection – 2", "Introspection – 3"]
        for index, (activity, label) in enumerate(zip(TOPICS, labels), 1):
            values = counts.get(activity, [0, 0, 0, 0])
            rows.append([str(index), label, *map(str, values), remarks.get(activity, "")])
        table = "".join("<a:tr>" + "".join(f"<a:tc><a:txBody><a:p><a:r><a:t>{escape(cell)}</a:t></a:r></a:p></a:txBody></a:tc>" for cell in row) + "</a:tr>" for row in rows)
        # Split the actual footer across runs, as in the original source deck.
        midpoint = len(footer) // 2
        footer_xml = "".join(f"<a:r><a:t>{escape(text)}</a:t></a:r>" for text in (footer[:midpoint], footer[midpoint:]))
        if footer_paragraphs:
            footer_xml = "<p:sp><p:txBody>" + "".join(f"<a:p><a:r><a:t>{escape(text)}</a:t></a:r></a:p>" for text in footer_paragraphs) + "</p:txBody></p:sp>"
        else:
            footer_xml = f"<a:p>{footer_xml}</a:p>"
        xml = f'<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:tbl>{table}</a:tbl>{footer_xml}</p:sld>'
        path = self.root / "reference.pptx"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("ppt/slides/slide1.xml", xml)
        return path

    def analysis(self, rows):
        return aggregate_file(self.source(rows), self.mapping, 2026, 3)

    @staticmethod
    def cell(result, activity, zone):
        return next(item for item in result["comparisons"] if item["activity"] == activity and item["zone"] == zone)

    def test_exact_original_footer_comma_and_split_runs(self):
        for footer in ("Last updated: 21-Oct, 2026", "Last updated: 21-Oct,2026", "Last updated: 21 October 2026"):
            with self.subTest(footer=footer):
                reference = read_reference(self.reference(footer=footer))
                self.assertEqual(reference["last_updated_date"], "2026-10-21")

    def test_original_footer_label_date_and_year_in_separate_shape_paragraphs(self):
        reference = read_reference(self.reference(footer_paragraphs=["Last updated: ", "21-Oct", ", 2026"]))
        self.assertEqual(reference["last_updated_date"], "2026-10-21")
        self.assertIn("Last updated: 21-Oct, 2026", reference["last_updated_text"])

    def test_foundation_cell_differences_show_dates_and_timing_without_claiming_cause(self):
        analysis = self.analysis([
            ["2026-07-01", "East zone", "E", "Foundation", 6, 1, "2026-10-01T12:00:00"],
            ["2026-08-01", "West zone", "W", "Foundation", 9, 1, "2026-10-01T12:00:00"],
            ["2026-09-01", "West zone", "W", "Foundation", 4, 1, "2026-10-22T12:00:00"],
            ["2026-06-30", "Canada", "C", "Foundation", 6, 1, "2026-10-01T12:00:00"],
        ])
        result = reconcile(self.reference({"Foundation": [6, 9, 6, 21]}), analysis, self.mapping)
        self.assertEqual(result["status"], "needs_review")
        total = self.cell(result, "Foundation", "Total")
        self.assertEqual(total["reference"]["value"], 21)
        self.assertEqual(total["current_value"], 19)
        self.assertEqual(total["difference_current_minus_reference"], -2)
        self.assertEqual(self.cell(result, "Foundation", "Canada")["outside_quarter"]["known_participants"], 6)
        west = self.cell(result, "Foundation", "West zone")
        self.assertEqual(west["submissions_after_reference_update"]["known_participants"], 4)
        self.assertEqual(west["evidence"][0]["certainty"], "timing fact; explanation is an inference")
        text = format_reconciliation_text(result)
        self.assertIn("original total 21; current source 19", text)
        self.assertIn("does not prove", text)
        self.assertEqual(text.count("confirm the rows and count definition behind the original"), 1)

    def test_outside_dates_bucket_q1_q2_q4_and_center_facts(self):
        analysis = self.analysis([
            ["2026-01-15", "Canada", "C", "Foundation", 1, 1, "2026-10-01"],
            ["2026-04-15", "Canada", "C", "Foundation", 2, 1, "2026-10-01"],
            ["2026-10-15", "Canada", "C", "Foundation", 3, 1, "2026-10-01"],
            ["2026-07-15", "East zone", "E", "Foundation", 6, 1, "2026-10-01"],
        ])
        result = reconcile(self.reference({"Foundation": [6, 0, 0, 6]}), analysis, self.mapping)
        self.assertEqual([item["event_period"] for item in result["outside_quarter"]], ["2026-Q1", "2026-Q2", "2026-Q4"])
        self.assertEqual(sum(item["known_participants"] for item in result["outside_quarter"]), 6)
        self.assertEqual(len(result["center_groups"]), 4)
        text = format_reconciliation_text(result)
        self.assertIn("synthetic.csv row 2: Foundation, Canada, C; event 2026-01-15; raw count '1'; known participants 1", text)
        self.assertIn("date-filter fact does not prove", text)

    def test_combined_initiations_remain_one_source_count_and_gap_is_unexplained(self):
        analysis = self.analysis([
            ["2026-07-01", "East zone", "E", "Agna / Shanthi / Thuriyam Initiations", 14, 1, "2026-10-01"],
            ["2026-08-01", "West zone", "W", "Initiations", 6, 1, "2026-10-01"],
        ])
        result = reconcile(self.reference({"Initiations": [14, 21, 0, 35]}), analysis, self.mapping)
        total = self.cell(result, "Initiations", "Total")
        self.assertEqual(total["current_value"], 20)
        self.assertEqual(total["difference_current_minus_reference"], -15)
        self.assertEqual(total["evidence"], [])
        self.assertEqual(result["source_records"][0]["raw_activity"], "Agna / Shanthi / Thuriyam Initiations")

    def test_reference_central_remark_preserved_without_fabricated_events(self):
        analysis = self.analysis([["2026-08-01", "West zone", "W", "Introspection 1", 5, 1, "2026-10-01"]])
        result = reconcile(self.reference({"Introspection 1": [0, 5, 0, 30]}, {"Introspection 1": "Central I1 - 25"}), analysis, self.mapping)
        total = self.cell(result, "Introspection 1", "Total")
        self.assertEqual(total["current_value"], 5)
        self.assertEqual(total["reference_remarks"], "Central I1 - 25")
        arithmetic = next(item for item in result["reference_arithmetic"] if item["activity"] == "Introspection 1")
        self.assertEqual(arithmetic["displayed_total_minus_zone_sum"], 25)
        self.assertEqual(len(result["source_records"]), 1)
        self.assertIn("printed zone cells sum to 5; printed total is 30", format_reconciliation_text(result))
        self.assertTrue(any(item["kind"] == "reference_remark" for item in result["outstanding_questions"]))

    def test_reference_blank_and_dash_are_preserved_and_shown_without_numeric_delta(self):
        analysis = self.analysis([["2026-08-01", "West zone", "W", "Foundation", 5, 1, "2026-10-01"]])
        result = reconcile(self.reference({"Foundation": [0, 5, 0, 5], "Introspection 3": [0, "   ", "-", "-"]}), analysis, self.mapping)
        west = self.cell(result, "Introspection 3", "West zone")
        self.assertEqual(west["reference"]["raw"], "   ")
        self.assertIsNone(west["difference_current_minus_reference"])
        text = format_reconciliation_text(result)
        self.assertIn("Introspection 3: original total -; current source 0", text)
        self.assertIn("West zone: original blank; current 0.", text)

    def test_unresolved_count_withholds_difference_and_keeps_source_row(self):
        analysis = self.analysis([["2026-08-21", "Canada", "C", "Introspection 2", "3 participants + 2 volunteers", 1, "2026-10-01"]])
        result = reconcile(self.reference({"Introspection 2": [0, 0, 5, 5]}), analysis, self.mapping)
        cell = self.cell(result, "Introspection 2", "Canada")
        self.assertIsNone(cell["current_value"])
        self.assertIsNone(cell["difference_current_minus_reference"])
        self.assertEqual(cell["current"]["unresolved_count_rows"][0]["row_number"], 2)
        self.assertEqual(result["source_records"][0]["date"], "2026-08-21")

    def test_approved_override_is_confirmed_evidence_not_rejected_or_reinterpreted(self):
        raw = "3 participants + 2 volunteers"
        path = self.source([["2026-08-21", "Canada", "C", "Introspection 2", raw, 1, "2026-10-01"]])
        correction = {"source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "sheet": path.name, "row_number": 2, "original_participants": raw, "participants": 3, "reason": "User confirmed three participants; volunteers are separate."}
        analysis = aggregate_file(path, {**self.mapping, "count_overrides": [correction]}, 2026, 3)
        result = reconcile(self.reference({"Introspection 2": [0, 0, 5, 5]}), analysis, self.mapping)
        self.assertEqual(self.cell(result, "Introspection 2", "Canada")["current_value"], 3)
        self.assertEqual(result["source_records"][0]["raw_participants"], raw)
        self.assertEqual(result["confirmed_count_corrections"][0]["participants"], 3)
        self.assertIn("approved count 3", format_reconciliation_text(result))

    def test_incomplete_or_fingerprint_mismatched_engine_audit_blocks(self):
        analysis = self.analysis([["2026-08-01", "West zone", "W", "Foundation", 5, 1, "2026-10-01"]])
        analysis["included_rows"][0]["source"]["file_sha256"] = "wrong"
        result = reconcile(self.reference(), analysis, self.mapping)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("fingerprints", result["blockers"][0]["message"])
        self.assertIn("Reconciliation unavailable", format_reconciliation_text(result))


if __name__ == "__main__":
    unittest.main()
