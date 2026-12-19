"""Small service fixtures. Run with TMPDIR on the selected reporting drive."""
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from xml.sax.saxutils import escape
import zipfile

import service


HEADERS = ["date", "zone", "center", "activity", "participants", "sessions", "Memo"]


def workbook(rows, comment=b""):
    data = io.BytesIO()
    records = []
    for number, values in enumerate([HEADERS, *rows], 1):
        cells = "".join(f'<c r="{chr(65 + index)}{number}" t="inlineStr"><is><t>{escape(str(value))}</t></is></c>' for index, value in enumerate(values))
        records.append(f'<row r="{number}">{cells}</row>')
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.comment = comment
        archive.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Sheet1" sheetId="1" r:id="r1"/></sheets></workbook>')
        archive.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Target="worksheets/sheet1.xml"/></Relationships>')
        archive.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>' + "".join(records) + "</sheetData></worksheet>")
    return data.getvalue()


def reference():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
    return data.getvalue()


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="gopal-service-test-")
        self.root = Path(self.temporary.name).absolute()
        self.project = self.root / "project"
        self.workspace = self.root / "workspace"
        self.project.mkdir()
        self.workspace.mkdir()
        settings = {"name": "Fixture reporting", "source": {"sheet_id": "fixture-sheet", "reference_presentation_id": "fixture-reference"}, "storage": {"runtime_root": str(self.workspace)}}
        self.mapping = {"sheet_name": "Sheet1", "header_row": 1, "columns": {name: name for name in HEADERS[:-1]}, "zone_map": {}, "activity_map": {}}
        (self.project / "project.json").write_text(json.dumps(settings))
        (self.project / "mapping.json").write_text(json.dumps(self.mapping))
        self.application = service.WorkspaceService(self.project, self.workspace)
        self.source = self.workspace / "source/center-activity.xlsx"
        self.source.parent.mkdir()

    def tearDown(self):
        self.temporary.cleanup()

    def install(self, rows, comment=b""):
        data = workbook(rows, comment)
        self.source.write_bytes(data)
        return data

    @staticmethod
    def pending_rows():
        return [["2026-08-21", "Canada", "Calgary", "Introspection 2", "3 participants + 2 volunteers", 1, "unchanged"], ["2026-08-01", "East zone", "A", "Foundation", 10, 1, "ordinary"]]

    def confirm(self):
        analysis = self.application.analyze(2026, 3)
        return self.application.confirm_count(2026, 3, 2, 3, "User confirmed three participants; volunteers excluded.", expected_semantic_id=analysis["issues"][0]["semantic_id"])

    def test_status_and_review_issue_preserve_originals(self):
        self.assertEqual(self.application.status()["status"], "source_required")
        original = self.install(self.pending_rows())
        analysis = self.application.analyze(2026, 3)
        self.assertEqual(analysis["workflow_status"], "needs_count_review")
        self.assertTrue(analysis["review"])
        self.assertEqual(analysis["issues"][0]["source_row"], 2)
        self.assertEqual(analysis["issues"][0]["date"], "2026-08-21")
        self.assertEqual(analysis["review_items"][0]["semantic_id"], analysis["issues"][0]["semantic_id"])
        self.assertEqual(analysis["review_items"][0]["sheet"], "Sheet1")
        self.assertEqual(analysis["review_items"][0]["display_count"], "Pending")
        self.assertEqual(analysis["provisional_totals"]["participants"], 10)
        self.assertEqual(self.source.read_bytes(), original)

    def test_confirmed_count_and_reason_persist_without_source_edits(self):
        original = self.install(self.pending_rows())
        analysis = self.confirm()
        self.assertEqual(analysis["status"], "ready")
        self.assertEqual(analysis["totals"]["participants"], 13)
        self.assertEqual(analysis["applied_count_overrides"][0]["original_participants"], "3 participants + 2 volunteers")
        self.assertEqual(self.source.read_bytes(), original)
        reopened = service.WorkspaceService(self.project, self.workspace)
        self.assertEqual(reopened.analyze(2026, 3)["totals"]["participants"], 13)
        self.assertTrue(any(item["action"] == "confirm_count" for item in reopened.history()))

    def test_zip_repacking_retains_semantic_correction(self):
        first = self.install(self.pending_rows(), b"first export")
        self.confirm()
        second = self.install(self.pending_rows(), b"repacked export")
        self.assertNotEqual(hashlib.sha256(first).hexdigest(), hashlib.sha256(second).hexdigest())
        analysis = self.application.analyze(2026, 3)
        self.assertEqual(analysis["status"], "ready")
        self.assertEqual(analysis["totals"]["participants"], 13)
        self.assertEqual(len(analysis["decisions"]), 1)

    def test_changed_nonmapped_row_contents_invalidate_and_revoke_decision(self):
        self.install(self.pending_rows())
        confirmed = self.confirm()
        decision_id = confirmed["decisions"][0]["id"]
        changed = self.pending_rows()
        changed[0][-1] = "source memo changed"
        self.install(changed)
        analysis = self.application.analyze(2026, 3)
        self.assertEqual(analysis["workflow_status"], "blocked")
        self.assertEqual(len(analysis["stale_decisions"]), 1)
        self.assertIsNone(analysis["totals"])
        revoked = self.application.revoke_count(decision_id, "The original source row changed.")
        self.assertEqual(revoked["workflow_status"], "needs_count_review")
        self.assertEqual(revoked["stale_decisions"], [])

    def test_stale_open_dialog_cannot_confirm_new_source_contents(self):
        self.install(self.pending_rows())
        issue = self.application.analyze(2026, 3)["issues"][0]
        changed = self.pending_rows()
        changed[0][2] = "Different center"
        self.install(changed)
        with self.assertRaisesRegex(service.ServiceError, "changed while"):
            self.application.confirm_count(2026, 3, 2, 3, "Confirmed", expected_semantic_id=issue["semantic_id"])
        self.assertEqual(self.application.status()["decisions"], [])

    def test_unknown_zone_is_not_a_count_review_or_a_confirmable_guess(self):
        self.install([["2026-08-21", "unmapped", "Center", "Foundation", 10, 1, ""]])
        analysis = self.application.analyze(2026, 3)
        self.assertEqual(analysis["workflow_status"], "blocked")
        self.assertFalse(analysis["review"])
        self.assertFalse(analysis["issues"][0]["can_confirm_count"])
        with self.assertRaisesRegex(service.ServiceError, "eligible"):
            self.application.confirm_count(2026, 3, 2, 10, "Do not guess the zone")

    def test_other_source_errors_mentioning_participants_are_not_count_reviews(self):
        for event_date, sessions in (("2026-08-21", "participants"), ("2026-08-21 participants", 1)):
            with self.subTest(event_date=event_date, sessions=sessions):
                self.install([[event_date, "Canada", "Center", "Foundation", 5, sessions, ""]])
                analysis = self.application.analyze(2026, 3)
                self.assertEqual(analysis["workflow_status"], "blocked")
                self.assertFalse(analysis["review"])
                self.assertFalse(analysis["issues"][0]["can_confirm_count"])
                with self.assertRaisesRegex(service.ServiceError, "eligible"):
                    self.application.confirm_count(2026, 3, 2, 5, "A session/date error is not a participant decision")

    def test_unmapped_financial_zero_rows_do_not_create_period_or_review_issues(self):
        rows = self.pending_rows() + [["", "", "", "", "", "", 0], ["", "", "", "", "", "", 0]]
        self.install(rows)
        analysis = self.application.analyze(2026, 3)
        self.assertEqual(analysis["workflow_status"], "needs_count_review")
        self.assertEqual(len(analysis["issues"]), 1)
        self.assertEqual(analysis["source_periods"]["row_count"], 2)
        self.assertEqual(analysis["source_periods"]["undated_source_rows"], [])
        self.assertEqual(analysis["source_periods"]["ignored_non_reporting_rows"], [4, 5])
        self.assertEqual(analysis["ignored_row_count"], 2)

    def test_session_only_zero_is_a_populated_reporting_field_in_period_inventory(self):
        self.install([["", "", "", "", "", 0, 0]])
        analysis = self.application.analyze(2026, 3)
        self.assertEqual(analysis["workflow_status"], "blocked")
        self.assertEqual(analysis["source_periods"]["row_count"], 1)
        self.assertEqual(analysis["source_periods"]["undated_source_rows"], [2])

    def test_count_confirmation_requires_numeric_count_and_nonblank_reason(self):
        self.install(self.pending_rows())
        with self.assertRaises(service.ServiceError):
            self.application.confirm_count(2026, 3, 2, 3, " ")
        with self.assertRaises(ValueError):
            self.application.confirm_count(2026, 3, 2, "three", "invalid count")
        self.assertEqual(self.application.status()["decisions"], [])

    def test_csv_import_selects_its_single_table_and_refresh_returns_to_google(self):
        text = io.StringIO(newline="")
        writer = csv.writer(text)
        writer.writerow(HEADERS)
        writer.writerow(["2026-08-01", "West zone", "Uploaded", "Foundation", 7, 1, ""])
        imported = self.application.import_source(text.getvalue().encode(), "original-export.csv")
        self.assertEqual(imported["status"], "imported")
        analysis = self.application.analyze(2026, 3)
        self.assertEqual(analysis["status"], "ready")
        self.assertEqual(analysis["totals"]["participants"], 7)
        self.assertEqual(analysis["source_mode"], "local_upload")
        data = workbook([["2026-08-01", "West zone", "Google", "Foundation", 9, 1, ""]])
        def download(url):
            content = data if "spreadsheets" in url else reference()
            return {"status": "downloaded", "data": content, "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        with patch.object(self.application, "_download", side_effect=download):
            refreshed = self.application.refresh_sources()
        self.assertEqual(refreshed["status"], "refreshed")
        self.assertEqual(self.application.analyze(2026, 3)["totals"]["participants"], 9)
        self.assertEqual(self.application.status()["source_mode"], "google")

    def test_upload_validation_and_failed_refresh_do_not_replace_existing_source(self):
        original = self.install(self.pending_rows())
        for filename in ("../escape.csv", "folder/file.xlsx", "folder\\file.csv", "legacy.xls"):
            with self.subTest(filename=filename):
                with self.assertRaises(service.ServiceError):
                    self.application.import_source(b"x", filename)
        with patch.object(service, "MAX_DOWNLOAD_BYTES", 1):
            with self.assertRaises(service.ServiceError):
                self.application.import_source(b"xx", "file.csv")
        with patch.object(self.application, "_download", return_value={"status": "access_required"}):
            outcome = self.application.refresh_sources()
        self.assertEqual(outcome["status"], "source_access_required")
        self.assertEqual(self.source.read_bytes(), original)

    def test_invalid_reference_refresh_is_validated_before_replacing_inputs(self):
        original = self.install(self.pending_rows())
        invalid = io.BytesIO()
        with zipfile.ZipFile(invalid, "w") as archive:
            archive.writestr("[Content_Types].xml", "fixture")
            archive.writestr("../outside.xml", "unsafe")
        def download(url):
            content = workbook(self.pending_rows()) if "spreadsheets" in url else invalid.getvalue()
            return {"status": "downloaded", "data": content}
        with patch.object(self.application, "_download", side_effect=download):
            with self.assertRaisesRegex(service.ServiceError, "unsafe"):
                self.application.refresh_sources()
        self.assertEqual(self.source.read_bytes(), original)

    def test_export_escapes_formula_strings_and_labels_partial_csv(self):
        rows = self.pending_rows()
        rows[1][2] = " =HYPERLINK(\"https://example.com\")"
        self.install(rows)
        exported = self.application.export_csv(2026, 3, "rows")
        self.assertTrue(exported["provisional"])
        with Path(exported["path"]).open(encoding="utf-8-sig", newline="") as stream:
            records = list(csv.DictReader(stream))
        self.assertEqual(records[0]["report_status"], "provisional_known_rows_only")
        self.assertTrue(records[0]["center"].startswith("'="))

    def test_repeated_csv_exports_keep_older_bytes_and_record_each_once(self):
        self.install([["2026-08-01", "Canada", "C", "Foundation", 2, 1, ""]])
        first = self.application.export_csv(2026, 3)
        original = Path(first["path"]).read_bytes()
        self.install([["2026-08-01", "Canada", "C", "Foundation", 7, 1, ""]])
        second = self.application.export_csv(2026, 3)
        self.assertNotEqual(first["path"], second["path"])
        self.assertEqual(Path(first["path"]).read_bytes(), original)
        self.assertNotEqual(Path(second["path"]).read_bytes(), original)
        events = [item for item in self.application.history() if item["action"] == "export"]
        self.assertEqual(len(events), 2)
        repeated = self.application.record_export(second["path"], 2026, 3, "centers", "ready")
        self.assertEqual(repeated["id"], second["history_event"]["id"])
        self.assertEqual(len([item for item in self.application.history() if item["action"] == "export"]), 2)

    def test_record_export_rejects_non_workspace_file(self):
        outside = self.root / "outside.csv"
        outside.write_text("preserve")
        with self.assertRaisesRegex(service.ServiceError, "inside"):
            self.application.record_export(outside, 2026, 3, "rows", "ready")

    def test_source_change_between_context_and_engine_requires_fresh_analysis(self):
        self.install([["2026-08-01", "Canada", "C", "Foundation", 2, 1, ""]])
        aggregate = service.engine.aggregate_file
        def change_before_aggregate(*args, **kwargs):
            self.install([["2026-08-01", "Canada", "C", "Foundation", 7, 1, ""]])
            return aggregate(*args, **kwargs)
        with patch.object(service.engine, "aggregate_file", side_effect=change_before_aggregate):
            with self.assertRaisesRegex(service.ServiceError, "changed while"):
                self.application.analyze(2026, 3)
        self.assertFalse((self.workspace / "service/analyses/2026-Q3.json").exists())

    def test_history_parses_one_snapshot_includes_gaps_and_all_program_submission_evidence(self):
        self.install([
            ["2025-10-01", "Canada", "Earlier center", "Foundation", 0, 1, ""],
            ["2026-01-01", "West zone", "Other-program center", "Outside report scope", 5, 1, ""],
            *self.pending_rows(),
        ])
        with patch.object(service.engine, "_load", wraps=service.engine._load) as load:
            with patch.object(self.application, "_download", side_effect=AssertionError("History must not refresh Google")):
                history = self.application.analyze_history(2026, 4)
        self.assertEqual(load.call_count, 1, "Eight quarters must reuse one parsed source snapshot")
        self.assertEqual(len(history["periods"]), 8)
        self.assertEqual(history["period_range"]["start"], {"year": 2025, "quarter": 1})
        coverage = {(item["year"], item["quarter"]): item for item in history["coverage"]}
        self.assertEqual(coverage[(2026, 1)]["submission_status"], "submitted_no_approved_activity")
        self.assertEqual(coverage[(2026, 1)]["submission_rows"], 1)
        self.assertEqual(coverage[(2026, 1)]["approved_activity_rows"], 0)
        self.assertEqual(coverage[(2026, 2)]["submission_status"], "no_submissions")
        self.assertEqual(coverage[(2026, 3)]["approved_activity_rows"], 2, "An unresolved approved-program count is still a submission")
        selected = history["periods"][-2]
        self.assertEqual(selected["provisional_totals"]["participants"], 10)
        self.assertTrue(selected["review"])
        self.assertTrue(selected["history_compact"])
        self.assertNotIn("excluded_rows", selected)
        self.assertNotIn("source_periods", selected)
        self.assertNotIn("raw_values", selected["included_rows"][0])
        self.assertEqual(set(selected["included_rows"][0]["source"]), {"sheet", "row_number"})
        self.assertNotIn("raw_count", selected["review_items"][0])
        self.assertFalse(history["roster_evidence"]["authoritative"])
        self.assertIn("Other-program center", {item["center"] for item in history["roster_evidence"]["centers"]})
        self.assertFalse(self.application.service_dir.exists(), "History must not save analyses, work history or a selected period")

    def test_history_preserves_selected_quarter_state_and_source_bytes(self):
        original = self.install(self.pending_rows())
        self.application.analyze(2026, 3)
        files = {path: path.read_bytes() for path in self.application.service_dir.rglob("*.json") if not path.name.startswith("._")}
        self.application.analyze_history(2026, 4)
        self.assertEqual({path: path.read_bytes() for path in self.application.service_dir.rglob("*.json") if not path.name.startswith("._")}, files)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(self.application._state()["latest_analysis"]["quarter"], 3)

    def test_history_fingerprints_revalidate_source_and_period_specific_decisions(self):
        self.install(self.pending_rows())
        with patch.object(service.engine, "aggregate_file", wraps=service.engine.aggregate_file) as aggregate:
            first = self.application.analyze_history(2026, 4)
            first["periods"][-2]["provisional_totals"]["participants"] = 999
            second = self.application.analyze_history(2026, 4)
            self.assertEqual(aggregate.call_count, 16)
            self.assertEqual(second["periods"][-2]["provisional_totals"]["participants"], 10, "A changed consumer result must not become the next source snapshot")
            self.assertEqual(first["cache_key"], second["cache_key"], "The UI can reuse results for an unchanged source and decision snapshot")
            self.confirm()
            before = aggregate.call_count
            corrected = self.application.analyze_history(2026, 4)
            self.assertEqual(aggregate.call_count, before + 8)
        self.assertNotEqual(second["decision_fingerprint"], corrected["decision_fingerprint"])
        self.assertEqual(second["source_identity"], corrected["source_identity"])
        q3, q4 = corrected["periods"][-2:]
        self.assertEqual(q3["totals"]["participants"], 13)
        self.assertNotIn("decisions", q3, "History does not repeat the full decision ledger")
        self.assertEqual(q4["provisional_totals"]["participants"], 0)
        changed = self.pending_rows()
        changed[0][-1] = "Changed source evidence"
        self.install(changed)
        stale = self.application.analyze_history(2026, 4)
        self.assertNotEqual(stale["source_identity"], corrected["source_identity"])
        self.assertEqual(stale["periods"][-2]["workflow_status"], "blocked")
        self.assertEqual(len(stale["periods"][-2]["stale_decisions"]), 1)

    def test_history_source_change_is_rejected_even_when_filesystem_timestamps_are_coarse(self):
        self.install([["2026-08-01", "Canada", "C", "Foundation", 2, 1, ""]])
        aggregate = service.engine.aggregate_file
        calls = []
        def replace_during_analysis(*args, **kwargs):
            calls.append(True)
            if len(calls) == 2:
                self.install([["2026-08-01", "Canada", "C", "Foundation", 7, 1, ""]])
            return aggregate(*args, **kwargs)
        with patch.object(self.application, "_source_version", return_value=(1, 2, 3, 4, 5)):
            with patch.object(service.engine, "aggregate_file", side_effect=replace_during_analysis):
                with self.assertRaisesRegex(service.ServiceError, "changed while"):
                    self.application.analyze_history(2026, 4)
        self.assertFalse(self.application.service_dir.exists())

    def test_history_coverage_retains_unknown_and_undated_submissions_without_claiming_absence(self):
        self.install([
            ["2026-08-01", "Unverified zone", "Unmapped center", "Outside report scope", 2, 1, ""],
            ["2026-08-01", "Canada", "", "Foundation", 2, 1, ""],
            ["", "Canada", "Undated center", "Outside report scope", 2, 1, ""],
        ])
        history = self.application.analyze_history(2026, 3, quarters=2)
        selected = history["coverage"][-1]
        self.assertEqual(selected["submission_rows"], 2)
        self.assertEqual(selected["unmapped_zone_rows"], 1)
        self.assertEqual(selected["unidentified_center_rows"], 1)
        self.assertTrue(all(item["coverage_uncertain"] for item in history["coverage"]))
        self.assertEqual(len(history["unassigned_source_rows"]), 1)
        observed = next(item for item in selected["centers"] if item["center"] == "Unmapped center")
        self.assertIsNone(observed["zone"])
        self.assertEqual(observed["raw_zone"], "Unverified zone")

    def test_history_bounds_and_mapping_changes_are_validated(self):
        self.install(self.pending_rows())
        for quarters in (0, 9, True, "8"):
            with self.subTest(quarters=quarters):
                with self.assertRaises(service.ServiceError):
                    self.application.analyze_history(2026, 3, quarters=quarters)
        first = self.application.analyze_history(2026, 3, quarters=1)
        self.mapping["date_format"] = "%Y-%m-%d"
        (self.project / "mapping.json").write_text(json.dumps(self.mapping))
        second = self.application.analyze_history(2026, 3, quarters=1)
        self.assertNotEqual(first["cache_key"], second["cache_key"])
        self.assertEqual(second["periods"][0]["provisional_totals"]["participants"], 10)

    def test_multi_quarter_distribution_and_current_quarter_warning(self):
        self.install([["2026-01-01", "Canada", "C", "Foundation", 1, 1, ""], ["2026-08-01", "Canada", "C", "Foundation", 2, 1, ""], ["2026-11-01", "Canada", "C", "Foundation", 3, 1, ""]])
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc).astimezone(tz) if tz else datetime(2026, 12, 5, 20, 0)
        with patch.object(service, "datetime", Clock):
            analysis = self.application.analyze(2026, 4)
        self.assertTrue(analysis["incomplete_current_quarter"])
        self.assertEqual([item["quarter"] for item in analysis["source_periods"]["periods"]], [1, 3, 4])
        self.assertEqual(analysis["source_periods"]["row_count"], 3)

    def test_current_quarter_csv_is_explicitly_partial_even_when_counts_are_ready(self):
        self.install([["2026-08-01", "Canada", "C", "Foundation", 2, 1, ""]])
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 8, 15, 20, 0, tzinfo=timezone.utc).astimezone(tz) if tz else datetime(2026, 8, 15, 20, 0)
        with patch.object(service, "datetime", Clock):
            exported = self.application.export_csv(2026, 3)
        self.assertFalse(exported["provisional"])
        self.assertTrue(exported["partial_quarter"])
        self.assertIn("-partial-quarter-", exported["filename"])
        self.assertEqual(exported["workflow_status"], "partial_quarter")
        self.assertEqual(exported["history_event"]["status"], "partial_quarter")
        with Path(exported["path"]).open(encoding="utf-8-sig", newline="") as stream:
            records = list(csv.DictReader(stream))
        self.assertEqual(records[0]["report_status"], "partial_quarter")

    def test_current_quarter_pending_csv_keeps_review_priority_and_both_file_labels(self):
        self.install(self.pending_rows())
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 8, 15, 20, 0, tzinfo=timezone.utc).astimezone(tz) if tz else datetime(2026, 8, 15, 20, 0)
        with patch.object(service, "datetime", Clock):
            exported = self.application.export_csv(2026, 3)
        self.assertTrue(exported["provisional"])
        self.assertTrue(exported["partial_quarter"])
        self.assertIn("-provisional-partial-quarter-", exported["filename"])
        self.assertEqual(exported["history_event"]["status"], "needs_count_review")
        with Path(exported["path"]).open(encoding="utf-8-sig", newline="") as stream:
            records = list(csv.DictReader(stream))
        self.assertEqual(records[0]["report_status"], "provisional_known_rows_only_partial_quarter")

    def test_owned_snapshot_cache_is_bounded_and_decision_evidence_is_preserved(self):
        first = workbook(self.pending_rows(), b"source decision")
        self.application.import_source(first, "original.xlsx")
        self.confirm()
        first_hash = hashlib.sha256(first).hexdigest()
        unowned = self.workspace / "source/snapshots/user-file.csv"
        unowned.write_text("user input,keep")
        for index in range(12):
            self.application.import_source(workbook(self.pending_rows(), f"repack {index}".encode()), "original.xlsx")
        manifest = json.loads((self.workspace / "service/snapshots.json").read_text())
        self.assertLessEqual(len(manifest["snapshots"]), service.SNAPSHOT_LIMIT + 1)
        self.assertTrue(any(item["sha256"] == first_hash for item in manifest["snapshots"]))
        self.assertEqual(unowned.read_text(), "user input,keep")
        self.assertEqual(self.application.analyze(2026, 3)["status"], "ready")

    def test_unplugged_workspace_is_not_recreated_and_marker_changes_block_writes(self):
        self.install(self.pending_rows())
        moved = self.root / "workspace-away"
        self.workspace.rename(moved)
        with self.assertRaisesRegex(service.ServiceError, "Reconnect"):
            self.application.analyze(2026, 3)
        self.assertFalse(self.workspace.exists())
        moved.rename(self.workspace)
        self.application.marker_path.unlink()
        with self.assertRaisesRegex(service.ServiceError, "marker"):
            self.application.analyze(2026, 3)
        self.assertFalse(self.application.marker_path.exists())

    def test_windows_compatible_write_path_and_bounded_history(self):
        self.install([["2026-08-01", "Canada", "C", "Foundation", 2, 1, ""]])
        with patch.object(service.os, "supports_dir_fd", set()):
            analysis = self.application.analyze(2026, 3)
        self.assertEqual(analysis["status"], "ready")
        # Verify history policy without performing a hundred filesystem writes.
        many = [{"id": str(index), "action": "fixture"} for index in range(105)]
        self.application._write_json(self.workspace / "service/history.json", many)
        self.application._record("last")
        self.assertEqual(len(self.application.history()), service.HISTORY_LIMIT)
        self.assertEqual(self.application.history(1)[0]["action"], "last")

    def test_missing_iana_timezones_use_local_calendar_without_installation(self):
        self.install([["2026-08-01", "Canada", "C", "Foundation", 2, 1, ""]])
        with patch.object(service, "ZoneInfo", side_effect=service.ZoneInfoNotFoundError("fixture")):
            analysis = self.application.analyze(2026, 3)
        self.assertEqual(analysis["status"], "ready")

    def test_explicit_recipient_workspace_overrides_copied_creator_mount_metadata(self):
        settings = json.loads((self.project / "project.json").read_text())
        settings["storage"]["runtime_root"] = str(self.root / "retired-creator-workspace")
        (self.project / "project.json").write_text(json.dumps(settings))
        reopened = service.WorkspaceService(self.project, self.workspace)
        self.assertEqual(reopened.storage_root, self.workspace)
        self.assertEqual(reopened.status()["status"], "source_required")

    def test_fresh_recipient_import_review_and_ready_pptx_workflow_without_codex_runtime(self):
        from portable_pptx import render_report
        template = Path(__file__).resolve().parents[1] / "assets/report-template.pptx"
        self.application.import_source(workbook(self.pending_rows()), "Gopal source export.xlsx")
        review = self.application.analyze(2026, 3)
        exports = self.workspace / "service/exports"
        draft = render_report(review, template, exports / "recipient-review.pptx", reporting_date="2026-12-05")
        self.assertEqual(draft["status"], "needs_count_review")
        self.assertEqual(draft["known_attendance"], 10)
        self.assertTrue(Path(draft["path"]).is_relative_to(self.workspace))
        original = (self.workspace / "source/uploaded-source.xlsx").read_bytes()
        confirmed = self.confirm()
        final = render_report(confirmed, template, exports / "recipient-ready.pptx", reporting_date="2026-12-05")
        self.assertEqual(final["status"], "ready")
        self.assertEqual(final["known_attendance"], 13)
        self.assertEqual((self.workspace / "source/uploaded-source.xlsx").read_bytes(), original)
        reopened = service.WorkspaceService(self.project, self.workspace)
        self.assertEqual(reopened.analyze(2026, 3)["totals"]["participants"], 13)


if __name__ == "__main__":
    unittest.main()
