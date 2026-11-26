"""AppTest workflows against isolated, synthetic reporting workspaces.

These tests are skipped when Streamlit is not installed. Run with TMPDIR and
caches on the working drive; no original source or decision state is touched.
"""
import csv
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

try:
    import streamlit as st
    from streamlit.testing.v1 import AppTest
except ImportError:
    st = None
    AppTest = None

from service import WorkspaceService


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
        st.cache_resource.clear()
        self.app = self.new_app()

    def tearDown(self):
        st.cache_resource.clear()
        self.environment.stop()
        self.temporary.cleanup()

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
        self.assertTrue(any("attendance" in item.value.lower() and "confirmation" in item.value.lower() for item in self.app.warning))
        count_key = "count_value_" + audit["review_items"][0]["semantic_id"]
        self.assertIsNone(self.input("number_input", count_key).value)
        count_before = sum(item["action"] == "analyze" for item in self.service.history())
        self.app.run()
        self.assert_clean()
        self.assertEqual(sum(item["action"] == "analyze" for item in self.service.history()), count_before)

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
        self.click("prepare_pptx")
        first = dict(self.app.session_state["prepared_downloads"]["pptx"])
        self.assertTrue(first["data"].startswith(b"PK"))
        events = [item for item in self.service.history() if item["action"] == "export" and item["kind"] == "pptx"]
        self.assertEqual(len(events), 1)
        first_path = Path(events[0]["path"])
        first_bytes = first_path.read_bytes()
        self.analyze()
        self.click("prepare_pptx")
        second = self.app.session_state["prepared_downloads"]["pptx"]
        self.assertNotEqual(first["name"], second["name"])
        self.assertEqual(first_path.read_bytes(), first_bytes)
        self.assertEqual(len([item for item in self.service.history() if item["action"] == "export" and item["kind"] == "pptx"]), 2)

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
            self.assertEqual(self.button("prepare_pptx").label, "Prepare partial-quarter PowerPoint")
        self.click("prepare_centers_csv")
        self.service.import_source(self.csv_bytes(attendance=20), "updated-synthetic-export.csv")
        self.app.run()
        self.assert_clean()
        self.assertNotIn("report_audit", self.app.session_state)
        self.assertEqual(self.app.session_state["prepared_downloads"], {})
        self.assertTrue(any("source or a saved confirmation changed" in item.value.lower() for item in self.app.warning))

    def test_failed_refresh_requires_explicit_saved_source_choice(self):
        self.analyze()
        with patch.object(WorkspaceService, "_download", return_value={"status": "access_required", "message": "Synthetic permission failure"}):
            self.click("refresh_source")
        self.assertTrue(self.button("analyze_quarter").disabled)
        self.assertNotIn("report_audit", self.app.session_state)
        self.click("accept_saved_source")
        self.assertFalse(self.button("analyze_quarter").disabled)
        self.assertEqual(self.analyze()["provisional_totals"]["participants"], 10)


if __name__ == "__main__":
    unittest.main()
