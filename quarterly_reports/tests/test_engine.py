"""Behavioral checks for the source-to-report boundary (synthetic data only)."""

import csv
import hashlib
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from engine import ACTIVITIES, aggregate_file, inspect_file, load_file, quarter_bounds


MAPPING = {
    "columns": {
        "date": "date", "zone": "zone", "center": "center",
        "activity": "activity", "participants": "participants", "sessions": "sessions",
    },
    "header_row": 1,
    "zone_map": {"East": "East zone", "West": "West zone"},
}
HEADERS = list(MAPPING["columns"].values())


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def csv_source(self, rows, headers=None):
        path = self.root / "source.csv"
        with path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(headers or HEADERS)
            writer.writerows(rows)
        return path

    def aggregate(self, rows, mapping=None, year=2026, quarter=3):
        return aggregate_file(self.csv_source(rows), mapping or MAPPING, year, quarter)

    def test_quarter_bounds_include_last_day_and_exclude_next_quarter(self):
        report = self.aggregate([
            ["2026-06-30", "East", "A", "Foundation", 10, 1],
            ["2026-07-01", "East", "A", "Foundation", 20, 2],
            ["2026-09-30T23:59:59", "West", "B", "Foundation", 30, 3],
            ["2026-10-01", "Canada", "C", "Foundation", 40, 4],
        ])
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["totals"], {"participants": 50, "sessions": 5, "source_rows": 2})
        self.assertEqual(report["counts"]["excluded"], 2)
        self.assertEqual(quarter_bounds(2026, 4)[1].isoformat(), "2027-01-01")

    def test_loaded_snapshot_reuses_one_parse_without_changing_source_metadata(self):
        path = self.csv_source([
            ["2026-04-01", "East", "A", "Foundation", 7, 1],
            ["2026-07-01", "East", "A", "Foundation", 9, 1],
        ])
        loaded = load_file(path, MAPPING)
        original_metadata = dict(loaded[0])
        with patch("engine._load", side_effect=AssertionError("source was read again")):
            prior = aggregate_file(path, MAPPING, 2026, 2, loaded=loaded)
            selected = aggregate_file(path, MAPPING, 2026, 3, loaded=loaded)
        self.assertEqual(prior["totals"]["participants"], 7)
        self.assertEqual(selected["totals"]["participants"], 9)
        self.assertEqual(loaded[0], original_metadata)
        self.assertNotIn("sheet_name", loaded[0])
        self.assertIsNot(prior["source"], selected["source"])

    def test_all_requested_activities_and_conservation(self):
        rows = [["2026-07-10", ("East", "West", "Canada")[index % 3], f"Center {index % 2}", activity, index, 1] for index, activity in enumerate(ACTIVITIES)]
        report = self.aggregate(rows)
        self.assertEqual(report["status"], "ready")
        self.assertEqual({row["activity"] for row in report["center_rows"]}, set(ACTIVITIES))
        expected = sum(range(len(ACTIVITIES)))
        self.assertEqual(report["totals"]["participants"], expected)
        self.assertEqual(report["totals"]["sessions"], len(ACTIVITIES))
        self.assertTrue(report["conservation"]["passed"])
        self.assertEqual(sum(row["participants"] for row in report["center_rows"]), expected)
        self.assertEqual(sum(row["participants"] for row in report["zone_totals"]), expected)

    def test_combined_initiations_count_once_in_template_group(self):
        raw_activity = "Agna / Shanthi / Thuriyam Initiations"
        mapping = {**MAPPING, "activity_map": {raw_activity: "Initiations", "Agna initiation": "Initiations"}}
        report = self.aggregate([
            ["2026-07-01", "East", "A", raw_activity, 12, 1],
            ["2026-07-02", "East", "A", "Agna initiation", 5, 1],
        ], mapping)
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["totals"]["participants"], 17)
        self.assertEqual(report["totals"]["sessions"], 2)
        self.assertEqual(len(report["center_rows"]), 1)
        self.assertEqual(report["center_rows"][0]["activity"], "Initiations")
        self.assertEqual(report["included_rows"][0]["raw_activity"], raw_activity)

    def test_unrelated_topics_are_excluded_before_invalid_counts_dates_zones(self):
        report = self.aggregate([
            ["wrong date", "unknown", "", "Monthly meeting", "missing", "bad"],
            ["2026-07-01", "East", "A", "Foundation", 0, 0],
        ])
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["counts"], {"read": 2, "included": 1, "excluded": 1, "rejected": 0})
        self.assertEqual(report["totals"]["participants"], 0)

    def test_whitespace_only_styled_source_rows_are_empty(self):
        report = self.aggregate([
            ["2026-07-01", "East", "A", "Foundation", 10, 1],
            ["", "", "", "", "", " "],
        ])
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["counts"]["read"], 1)

    def test_unrelated_financial_zero_does_not_turn_blank_reporting_row_into_event(self):
        path = self.csv_source([
            ["2026-07-01", "East", "A", "Foundation", 10, 1, "NO", 0],
            ["", "", "", "", "", "", " ", 0],
        ], headers=[*HEADERS, "Is Studio?", "Total Amount"])
        report = aggregate_file(path, MAPPING, 2026, 3)
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["counts"], {"read": 1, "included": 1, "excluded": 0, "rejected": 0})
        self.assertEqual(report["ignored_row_count"], 1)
        self.assertEqual(report["ignored_rows"][0]["source"]["row_number"], 3)
        self.assertEqual(report["ignored_rows"][0]["raw_values"][-1], "0")
        self.assertTrue(report["conservation"]["passed"])

    def test_zero_in_any_mapped_reporting_field_still_requires_activity(self):
        for participant_count, sessions in ((0, ""), ("", 0)):
            with self.subTest(participants=participant_count, sessions=sessions):
                report = self.aggregate([["", "", "", "", participant_count, sessions]])
                self.assertEqual(report["status"], "blocked")
                self.assertEqual(report["counts"]["rejected"], 1)
                self.assertIn("Missing activity", report["blockers"][0]["message"])

    def test_blank_counts_block_final_totals_but_zero_is_valid(self):
        report = self.aggregate([
            ["2026-07-01", "East", "A", "Foundation", 0, 1],
            ["2026-07-02", "East", "A", "Foundation", "", 1],
        ])
        self.assertEqual(report["status"], "blocked")
        self.assertIsNone(report["totals"])
        self.assertEqual(report["center_rows"], [])
        self.assertEqual(report["provisional_totals"]["participants"], 0)
        self.assertIn("blank is not zero", report["blockers"][0]["message"])
        self.assertEqual(report["rejected_rows"][0]["source"]["row_number"], 3)
        self.assertEqual(report["rejected_rows"][0]["interpreted_values"][0], "2026-07-02")

    def test_nonnumeric_fractional_negative_and_nonfinite_counts_block(self):
        for value in ("ten", "1.5", "-1", "NaN", "Infinity"):
            with self.subTest(value=value):
                report = self.aggregate([["2026-07-01", "East", "A", "Foundation", value, 1]])
                self.assertEqual(report["status"], "blocked")
                self.assertEqual(report["counts"]["rejected"], 1)

    def test_unknown_zone_requires_explicit_mapping(self):
        rows = [["2026-07-01", "Boston", "A", "Foundation", 10, 1]]
        blocked = self.aggregate(rows)
        self.assertEqual(blocked["status"], "blocked")
        self.assertIn("zone_map", blocked["blockers"][0]["message"])
        verified_mapping = {**MAPPING, "zone_map": {**MAPPING["zone_map"], "Boston": "East zone"}}
        ready = self.aggregate(rows, verified_mapping)
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["center_rows"][0]["zone"], "East zone")

    def test_no_unverified_spelling_aliases(self):
        rows = [["2026-07-01", "East", "A", "Initiation - Shanti", 10, 1]]
        excluded = self.aggregate(rows)
        self.assertEqual(excluded["status"], "blocked")
        self.assertEqual(excluded["excluded_rows"][0]["reason"], "unrelated_activity")
        verified = {**MAPPING, "activity_map": {"Initiation - Shanti": "Initiation - Shanthi"}}
        included = self.aggregate(rows, verified)
        self.assertEqual(included["status"], "ready")
        self.assertEqual(included["totals"]["participants"], 10)

    def test_possible_duplicates_are_flagged_and_not_deduplicated(self):
        report = self.aggregate([
            ["2026-07-01", "East", "A", "Foundation", 10, 1],
            ["2026-07-01", "East", "A", "Foundation", 10, 1],
        ])
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["totals"]["participants"], 20)
        self.assertEqual(len(report["duplicates"]), 1)
        self.assertEqual([source["row_number"] for source in report["duplicates"][0]["source_rows"]], [2, 3])

    def test_sessions_assumption_must_be_explicit(self):
        mapping = {**MAPPING, "columns": {key: value for key, value in MAPPING["columns"].items() if key != "sessions"}}
        rows = [["2026-07-01", "East", "A", "Foundation", 10]]
        blocked = self.aggregate(rows, mapping)
        self.assertEqual(blocked["status"], "blocked")
        ready = self.aggregate(rows, {**mapping, "row_grain": "event"})
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["totals"]["sessions"], 1)
        self.assertTrue(any("explicitly event" in warning for warning in ready["warnings"]))

    def test_missing_period_and_ambiguous_dates_do_not_default(self):
        rows = [["07/01/2026", "East", "A", "Foundation", 10, 1]]
        self.assertEqual(self.aggregate(rows, year=None)["status"], "blocked")
        self.assertEqual(self.aggregate(rows, quarter=None)["status"], "blocked")
        self.assertEqual(self.aggregate(rows)["status"], "blocked")
        self.assertEqual(self.aggregate(rows, {**MAPPING, "date_format": "%m/%d/%Y"})["status"], "ready")

    def test_source_provenance_preserves_raw_rows_multiline_lines_and_file(self):
        path = self.csv_source([["2026-07-01", "East", "A\nCenter", "Foundation", "0010", "1"]])
        before = path.read_bytes()
        report = aggregate_file(path, MAPPING, 2026, 3)
        self.assertEqual(before, path.read_bytes())
        included = report["included_rows"][0]
        self.assertEqual(included["raw_values"][4], "0010")
        self.assertEqual(included["interpreted_values"][4], "0010")
        self.assertEqual(included["participants"], 10)
        self.assertEqual(included["source"]["source_line_start"], 2)
        self.assertEqual(included["source"]["source_line_end"], 3)
        self.assertEqual(included["source"]["file_sha256"], hashlib.sha256(before).hexdigest())

    def test_duplicate_or_missing_mapped_header_blocks(self):
        path = self.csv_source([["2026-07-01", "East", "A", "Foundation", 10, 1]], headers=[*HEADERS, "participants"])
        report = aggregate_file(path, MAPPING, 2026, 3)
        self.assertEqual(report["status"], "blocked")
        self.assertIn("exactly once", report["blockers"][0]["message"])

    def correction(self, path, original="3 participants + 2 volunteers", participants=3, **changes):
        return {
            "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "sheet": path.name, "row_number": 2,
            "original_participants": original, "participants": participants,
            "reason": "User confirmed volunteers are excluded from participant count.",
            **changes,
        }

    def test_explicit_count_override_applies_and_preserves_original_and_reason(self):
        original = "3 participants + 2 volunteers"
        path = self.csv_source([["2026-07-01", "Canada", "Calgary", "Foundation", original, 1]])
        unchanged = path.read_bytes()
        override = self.correction(path)
        report = aggregate_file(path, {**MAPPING, "count_overrides": [override]}, 2026, 3)
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["totals"]["participants"], 3)
        self.assertEqual(report["included_rows"][0]["raw_values"][4], original)
        self.assertEqual(report["included_rows"][0]["count_override"]["reason"], override["reason"])
        self.assertEqual(report["applied_count_overrides"][0]["original_participants"], original)
        self.assertEqual(report["applied_count_overrides"][0]["source_sha256"], override["source_sha256"])
        self.assertEqual(path.read_bytes(), unchanged)
        self.assertTrue(report["conservation"]["passed"])

    def test_count_override_rejects_source_fingerprint_mismatch(self):
        path = self.csv_source([["2026-07-01", "Canada", "Calgary", "Foundation", "3 participants + 2 volunteers", 1]])
        override = self.correction(path, source_sha256="0" * 64)
        report = aggregate_file(path, {**MAPPING, "count_overrides": [override]}, 2026, 3)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["applied_count_overrides"], [])
        self.assertIn("fingerprint", report["blockers"][0]["message"])

    def test_count_override_rejects_original_value_mismatch(self):
        path = self.csv_source([["2026-07-01", "Canada", "Calgary", "Foundation", "3 participants + 2 volunteers", 1]])
        override = self.correction(path, original="different original")
        report = aggregate_file(path, {**MAPPING, "count_overrides": [override]}, 2026, 3)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["applied_count_overrides"], [])
        self.assertIn("original_participants", report["blockers"][0]["message"])

    def test_count_override_requires_correct_sheet_unique_row_and_explanation(self):
        path = self.csv_source([["2026-07-01", "Canada", "Calgary", "Foundation", "3 participants + 2 volunteers", 1]])
        cases = [
            [self.correction(path, sheet="Wrong sheet")],
            [self.correction(path, row_number=1)],
            [self.correction(path, reason=" ")],
            [self.correction(path, participants="three")],
            [self.correction(path), self.correction(path)],
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                report = aggregate_file(path, {**MAPPING, "count_overrides": overrides}, 2026, 3)
                self.assertEqual(report["status"], "blocked")
                self.assertEqual(report["applied_count_overrides"], [])

    def make_xlsx(self, extra_members=None):
        path = self.root / "source.xlsx"
        workbook = '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Activity data" sheetId="1" r:id="rId1"/></sheets></workbook>'
        relations = '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>'
        header_cells = "".join(f'<c r="{chr(65 + index)}1" t="inlineStr"><is><t>{name}</t></is></c>' for index, name in enumerate(HEADERS))
        row = '<c r="A2" t="inlineStr"><is><t>2026-07-01</t></is></c><c r="B2" t="inlineStr"><is><t>East</t></is></c><c r="C2" t="inlineStr"><is><t>A</t></is></c><c r="D2" t="inlineStr"><is><t>Foundation</t></is></c><c r="E2"><f>5+5</f><v>10</v></c><c r="F2"><v>1</v></c>'
        sheet = f'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1">{header_cells}</row><row r="2">{row}</row></sheetData></worksheet>'
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("xl/workbook.xml", workbook)
            archive.writestr("xl/_rels/workbook.xml.rels", relations)
            archive.writestr("xl/worksheets/sheet1.xml", sheet)
            for name, contents in (extra_members or {}).items():
                archive.writestr(name, contents)
        return path

    def test_xlsx_inventory_and_formula_provenance(self):
        path = self.make_xlsx()
        inventory = inspect_file(path)
        self.assertEqual(inventory["status"], "ready")
        self.assertEqual(inventory["sheets"][0]["name"], "Activity data")
        self.assertEqual(inventory["sheets"][0]["header_candidates"][0]["values"], HEADERS)
        report = aggregate_file(path, {**MAPPING, "sheet_name": "Activity data"}, 2026, 3)
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["included_rows"][0]["formulas"], {"E2": "5+5"})
        self.assertEqual(report["included_rows"][0]["interpreted_values"][0], "2026-07-01")
        self.assertTrue(any("cached values" in warning for warning in report["warnings"]))

    def test_zip_traversal_and_xml_entities_rejected(self):
        unsafe = self.make_xlsx({"../outside.xml": "bad"})
        self.assertEqual(inspect_file(unsafe)["status"], "blocked")
        entity = self.make_xlsx({"xl/styles.xml": '<!DOCTYPE x [<!ENTITY y "bad">]><x>&y;</x>'})
        self.assertEqual(inspect_file(entity)["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
