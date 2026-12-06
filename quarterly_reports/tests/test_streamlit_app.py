"""AppTest workflows against isolated, synthetic reporting workspaces.

These tests are skipped when Streamlit is not installed. Run with TMPDIR and
caches on the working drive; no original source or decision state is touched.
"""
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from xml.sax.saxutils import escape
import zipfile

try:
    import streamlit as st
    from streamlit.testing.v1 import AppTest
except ImportError:
    st = None
    AppTest = None

from service import WorkspaceService
from app_server import ReportApplication


PROJECT = Path(__file__).resolve().parents[1]


@unittest.skipIf(AppTest is None, "Streamlit AppTest is optional outside the app environment")
class StreamlitWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="gopal-streamlit-test-")
        self.root = Path(self.temporary.name).absolute()
        self.project = self.root / "project"
        self.workspace = self.root / "workspace"
        (self.project / "assets").mkdir(parents=True)
        self.workspace.mkdir()
        shutil.copy2(PROJECT / "assets/report-template.pptx", self.project / "assets/report-template.pptx")
        self.mapping = json.loads((PROJECT / "mapping.json").read_text())
        self.mapping["count_overrides"] = []
        self.columns = [self.mapping["columns"][field] for field in ("date", "zone", "center", "activity", "participants")]
        (self.project / "mapping.json").write_text(json.dumps(self.mapping))
        settings = {"name": "Synthetic Streamlit fixture", "source": {"sheet_id": "fixture", "reference_presentation_id": "fixture-reference"}, "storage": {"runtime_root": None}}
        (self.project / "project.json").write_text(json.dumps(settings))
        self.service = WorkspaceService(self.project, self.workspace)
        self.source_bytes = self.csv_bytes()
        self.service.import_source(self.source_bytes, "synthetic-original-export.csv")
        self.environment = patch.dict(os.environ, {"SKY_REPORT_PROJECT": str(self.project), "SKY_REPORT_WORKSPACE": str(self.workspace), "SKY_REPORT_TOKEN": "", "STREAMLIT_BROWSER_GATHER_USAGE_STATS": "false"})
        self.environment.start()
        self.network = patch("urllib.request.urlopen", side_effect=AssertionError("Synthetic UI tests must not contact Google"))
        self.network_mock = self.network.start()
        st.cache_resource.clear()
        self.app = self.new_app()

    def tearDown(self):
        st.cache_resource.clear()
        self.network.stop()
        self.environment.stop()
        self.temporary.cleanup()
        self.assertEqual(self.network_mock.call_count, 0, "Rendering or generating from synthetic fixtures must not make real network calls")

    def csv_bytes(self, attendance=10):
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(self.columns)
        writer.writerows([
            ["2026-08-21", "Canada", "Synthetic Calgary Center", "Introspection 2", "3 participants + 2 volunteers "],
            ["2026-08-01", "US East Zone", "Synthetic East Center", "Foundation Course", attendance],
            ["2026-11-01", "US West Zone", "Synthetic West Center", "Foundation Course", 4],
        ])
        return stream.getvalue().encode("utf-8")

    def linked_workbook(self, attendance):
        rows = list(csv.reader(io.StringIO(self.csv_bytes(attendance).decode("utf-8"))))
        records = []
        for number, values in enumerate(rows, 1):
            cells = "".join(f'<c r="{chr(65 + index)}{number}" t="inlineStr"><is><t>{escape(str(value))}</t></is></c>' for index, value in enumerate(values))
            records.append(f'<row r="{number}">{cells}</row>')
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
            sheet = escape(self.mapping["sheet_name"], {'"': "&quot;"})
            archive.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="' + sheet + '" sheetId="1" r:id="r1"/></sheets></workbook>')
            archive.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Target="worksheets/sheet1.xml"/></Relationships>')
            archive.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>' + "".join(records) + "</sheetData></worksheet>")
        return data.getvalue()

    def linked_download(self, attendance, calls=None):
        workbook = self.linked_workbook(attendance)
        template = (self.project / "assets/report-template.pptx").read_bytes()
        def download(url):
            kind = "sheet" if "spreadsheets" in url else "reference"
            if calls is not None:
                calls.append(kind)
            content = workbook if kind == "sheet" else template
            return {"status": "downloaded", "data": content, "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        return download

    def install_linked_cache(self, attendance=10):
        with patch.object(WorkspaceService, "_download", side_effect=self.linked_download(attendance)):
            self.assertEqual(self.service.refresh_sources()["status"], "refreshed")
        self.app.run()
        self.assert_clean()
        self.assertEqual(self.service.status()["source_mode"], "google")

    def new_app(self):
        app = AppTest.from_file(str(PROJECT / "streamlit_app.py"), default_timeout=20)
        app.session_state["report_year"] = 2026
        app.session_state["report_quarter"] = 3
        app.run()
        self.assert_clean(app)
        return app

    def assert_clean(self, app=None):
        app = app or self.app
        self.assertEqual(len(app.exception), 0, [item.message for item in app.exception])

    def button(self, key=None, label=None, app=None):
        app = app or self.app
        return next(item for item in app.button if (key is None or item.key == key) and (label is None or item.label == label))

    def input(self, collection, key, app=None):
        app = app or self.app
        return next(item for item in getattr(app, collection) if item.key == key)

    def click(self, key=None, label=None):
        self.button(key, label).click().run()
        self.assert_clean()

    def analyze(self):
        self.click("analyze_quarter")
        return self.app.session_state["report_audit"]

    def confirm_fixture(self):
        audit = self.app.session_state["report_audit"]
        identity = audit["review_items"][0]["semantic_id"]
        self.input("number_input", "count_value_" + identity).set_value(3)
        self.input("text_input", "count_reason_" + identity).set_value("Synthetic fixture only: three participants; volunteers excluded.")
        self.click(label="Save confirmed count")
        return self.app.session_state["report_audit"]

    def test_initial_smoke_and_pending_analysis_are_explicit_and_correct(self):
        self.assertNotIn("report_audit", self.app.session_state)
        self.assertFalse(self.button("analyze_quarter").disabled)
        self.assertFalse(any(item["action"] == "analyze" for item in self.service.history()))
        audit = self.analyze()
        self.assertEqual(audit["workflow_status"], "needs_count_review")
        self.assertEqual(audit["provisional_totals"]["participants"], 10)
        self.assertEqual(len(audit["review_items"]), 1)
        self.assertEqual(audit["review_items"][0]["raw_count"], "3 participants + 2 volunteers ")
        self.assertEqual(audit["review_items"][0]["source_row"], 2)
        prepared = self.app.session_state["prepared_downloads"]["pptx"]
        self.assertEqual(prepared["status"], "needs_count_review")
        self.assertTrue(prepared["data"].startswith(b"PK"))
        self.assertTrue(any("attendance" in item.value.lower() and "confirmation" in item.value.lower() for item in self.app.warning))
        count_key = "count_value_" + audit["review_items"][0]["semantic_id"]
        self.assertIsNone(self.input("number_input", count_key).value)
        count_before = sum(item["action"] == "analyze" for item in self.service.history())
        exports_before = sum(item["action"] == "export" for item in self.service.history())
        self.app.run()
        self.assert_clean()
        self.assertEqual(sum(item["action"] == "analyze" for item in self.service.history()), count_before)
        self.assertEqual(sum(item["action"] == "export" for item in self.service.history()), exports_before)

    def test_blank_count_and_reason_cannot_save_then_confirmed_fixture_persists(self):
        audit = self.analyze()
        semantic = audit["review_items"][0]["semantic_id"]
        self.click(label="Save confirmed count")
        self.assertTrue(any("No count has been selected" in item.value for item in self.app.error))
        self.assertEqual(self.service.status()["decisions"], [])
        self.input("number_input", "count_value_" + semantic).set_value(3)
        self.click(label="Save confirmed count")
        self.assertTrue(any("Add a reason" in item.value for item in self.app.error))
        self.assertEqual(self.service.status()["decisions"], [])
        ready = self.confirm_fixture()
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["totals"]["participants"], 13)
        self.assertEqual((self.workspace / "source/uploaded-source.csv").read_bytes(), self.source_bytes)
        self.assertEqual(len(self.service.status()["decisions"]), 1)
        fresh = self.new_app()
        self.button(key="analyze_quarter", app=fresh).click().run()
        self.assert_clean(fresh)
        self.assertEqual(fresh.session_state["report_audit"]["totals"]["participants"], 13)

    def test_powerpoint_export_is_repeatable_and_earlier_file_stays_unchanged(self):
        self.analyze()
        self.confirm_fixture()
        previous_exports = len([item for item in self.service.history() if item["action"] == "export" and item["kind"] == "pptx"])
        self.click("prepare_pptx")
        first = dict(self.app.session_state["prepared_downloads"]["pptx"])
        self.assertTrue(first["data"].startswith(b"PK"))
        events = [item for item in self.service.history() if item["action"] == "export" and item["kind"] == "pptx"]
        self.assertEqual(len(events), previous_exports + 1)
        first_path = Path(events[-1]["path"])
        first_bytes = first_path.read_bytes()
        self.analyze()
        second = self.app.session_state["prepared_downloads"]["pptx"]
        self.assertNotEqual(first["name"], second["name"])
        self.assertEqual(first_path.read_bytes(), first_bytes)
        self.assertEqual(len([item for item in self.service.history() if item["action"] == "export" and item["kind"] == "pptx"]), previous_exports + 2)

    def test_quarter_and_external_source_changes_clear_analysis_and_prepared_downloads(self):
        self.analyze()
        self.click("prepare_centers_csv")
        self.assertIn("centers_csv", self.app.session_state["prepared_downloads"])
        self.input("selectbox", "report_quarter").set_value(4).run()
        self.assert_clean()
        self.assertNotIn("report_audit", self.app.session_state)
        self.assertEqual(self.app.session_state["prepared_downloads"], {})
        q4 = self.analyze()
        self.assertEqual(q4["period"]["quarter"], 4)
        self.assertEqual(q4["totals"]["participants"], 4)
        if q4.get("incomplete_current_quarter"):
            self.assertTrue(any("Ready as a partial-quarter report" in item.value for item in self.app.success))
            self.assertEqual(self.app.session_state["prepared_downloads"]["pptx"]["status"], "partial_quarter")
        self.click("prepare_centers_csv")
        self.service.import_source(self.csv_bytes(attendance=20), "updated-synthetic-export.csv")
        self.app.run()
        self.assert_clean()
        self.assertNotIn("report_audit", self.app.session_state)
        self.assertEqual(self.app.session_state["prepared_downloads"], {})
        self.assertTrue(any("source or a saved confirmation changed" in item.value.lower() for item in self.app.warning))

    def test_generate_refreshes_linked_data_then_analyzes_and_stages_one_report(self):
        self.install_linked_cache(attendance=5)
        calls = []
        original_analyze = WorkspaceService.analyze
        original_export = ReportApplication.export
        def analyze(service, year, quarter):
            calls.append("analyze")
            return original_analyze(service, year, quarter)
        def export(application, data):
            calls.append("export")
            return original_export(application, data)
        with patch.object(WorkspaceService, "_download", side_effect=self.linked_download(23, calls)) as download:
            with patch.object(WorkspaceService, "analyze", autospec=True, side_effect=analyze):
                with patch.object(ReportApplication, "export", autospec=True, side_effect=export):
                    self.app.run()
                    self.assert_clean()
                    self.assertEqual(calls, [])
                    audit = self.analyze()
                    self.assertEqual(calls[:3], ["sheet", "reference", "analyze"])
                    self.assertEqual(calls.count("export"), 1)
                    self.assertLess(calls.index("analyze"), calls.index("export"))
                    self.assertEqual(audit["provisional_totals"]["participants"], 23)
                    self.assertEqual(audit["source_mode"], "google")
                    self.assertEqual(self.app.session_state["report_source_basis"], "latest_linked")
                    self.assertTrue(self.app.session_state["prepared_downloads"]["pptx"]["data"].startswith(b"PK"))
                    completed_calls = list(calls)
                    self.app.run()
                    self.assert_clean()
                    self.assertEqual(download.call_count, 2)
                    self.assertEqual(calls, completed_calls, "A plain rerender must not refresh, analyze or stage another report")

    def test_failed_generate_clears_stale_report_until_explicit_saved_data_choice(self):
        self.install_linked_cache()
        with patch.object(WorkspaceService, "_download", side_effect=self.linked_download(10)):
            self.analyze()
        self.click("prepare_centers_csv")
        self.assertIn("centers_csv", self.app.session_state["prepared_downloads"])
        before = sum(item["action"] == "analyze" for item in self.service.history())
        with patch.object(WorkspaceService, "_download", return_value={"status": "access_required", "message": "Synthetic permission failure"}):
            self.click("analyze_quarter")
        self.assertFalse(self.button("analyze_quarter").disabled, "The user may retry a fresh linked download")
        self.assertNotIn("report_audit", self.app.session_state)
        self.assertEqual(self.app.session_state["prepared_downloads"], {})
        self.assertEqual(sum(item["action"] == "analyze" for item in self.service.history()), before)
        self.click("accept_saved_source")
        self.assertFalse(self.button("analyze_quarter").disabled)
        self.assertNotIn("report_audit", self.app.session_state)
        with patch.object(WorkspaceService, "_download", side_effect=AssertionError("The explicit saved-data choice must bypass the failed refresh")) as retry:
            audit = self.analyze()
        self.assertEqual(retry.call_count, 0)
        self.assertEqual(audit["provisional_totals"]["participants"], 10)
        self.assertEqual(self.app.session_state["report_source_basis"], "saved_linked")
        self.assertTrue(any("saved" in item.value.lower() for item in [*self.app.warning, *self.app.info, *self.app.caption]))
        after_saved = sum(item["action"] == "analyze" for item in self.service.history())
        with patch.object(WorkspaceService, "_download", return_value={"status": "access_required"}) as next_refresh:
            self.click("analyze_quarter")
        self.assertEqual(next_refresh.call_count, 2, "Choosing saved data once must not silently opt into stale data on later generations")
        self.assertNotIn("report_audit", self.app.session_state)
        self.assertEqual(sum(item["action"] == "analyze" for item in self.service.history()), after_saved)

    def test_uploaded_file_generation_keeps_selected_source_and_never_refreshes_google(self):
        original = (self.workspace / "source/uploaded-source.csv").read_bytes()
        with patch.object(WorkspaceService, "_download", side_effect=AssertionError("An uploaded source must remain active")) as download:
            first = self.analyze()
            self.app.run()
            self.assert_clean()
            second = self.analyze()
        self.assertEqual(download.call_count, 0)
        self.assertEqual(first["provisional_totals"]["participants"], 10)
        self.assertEqual(second["provisional_totals"]["participants"], 10)
        self.assertEqual(self.app.session_state["report_source_basis"], "uploaded")
        self.assertEqual(self.service.status()["source_mode"], "local_upload")
        self.assertEqual((self.workspace / "source/uploaded-source.csv").read_bytes(), original)

    def test_report_analysis_remains_visible_when_powerpoint_staging_fails_and_can_retry(self):
        with patch.object(ReportApplication, "export", side_effect=ValueError("Synthetic report file failure")):
            audit = self.analyze()
        self.assertEqual(audit["provisional_totals"]["participants"], 10)
        self.assertEqual(self.app.session_state["powerpoint_stage_error"], "Synthetic report file failure")
        self.assertTrue(any("Synthetic report file failure" in item.value for item in [*self.app.warning, *self.app.error]))
        self.assertNotIn("pptx", self.app.session_state.get("prepared_downloads", {}))
        self.click("prepare_pptx")
        self.assertTrue(self.app.session_state["prepared_downloads"]["pptx"]["data"].startswith(b"PK"))


if __name__ == "__main__":
    unittest.main()
