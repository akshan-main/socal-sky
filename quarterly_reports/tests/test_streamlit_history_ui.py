"""Historical website views with isolated, synthetic reporting records."""
import csv
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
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
class HistoricalViewsUITests(unittest.TestCase):
    def setUp(self):
        test_root = Path(os.environ.get("SKY_REPORT_TEST_TMPDIR", tempfile.gettempdir())).resolve()
        self.temporary = tempfile.TemporaryDirectory(prefix="history-ui-fixture-", dir=test_root)
        self.root = Path(self.temporary.name)
        self.project, self.workspace = self.root / "project", self.root / "workspace"
        (self.project / "assets").mkdir(parents=True)
        self.workspace.mkdir()
        shutil.copy2(PROJECT / "assets/report-template.pptx", self.project / "assets/report-template.pptx")
        mapping = json.loads((PROJECT / "mapping.json").read_text())
        mapping["count_overrides"] = []
        (self.project / "mapping.json").write_text(json.dumps(mapping))
        (self.project / "project.json").write_text(json.dumps({"name": "Synthetic historical reports", "source": {"sheet_id": "fixture", "reference_presentation_id": "fixture-reference"}}))
        self.columns = [mapping["columns"][field] for field in ("date", "zone", "center", "activity", "participants")]
        self.service = WorkspaceService(self.project, self.workspace)
        self.service.import_source(self.csv_bytes(), "historical-example.csv")
        self.environment = patch.dict(os.environ, {"SKY_REPORT_MODE": "local", "SKY_REPORT_PROJECT": str(self.project), "SKY_REPORT_WORKSPACE": str(self.workspace), "SKY_REPORT_TOKEN": "", "STREAMLIT_BROWSER_GATHER_USAGE_STATS": "false"})
        self.environment.start()
        self.network = patch("urllib.request.urlopen", side_effect=AssertionError("Historical fixture tests must not contact the network"))
        self.network_mock = self.network.start()
        self.disk = patch("app_server.shutil.disk_usage", return_value=SimpleNamespace(free=32 * 1024**3))
        self.disk.start()
        st.cache_resource.clear()
        self.app = AppTest.from_file(str(PROJECT / "streamlit_app.py"), default_timeout=30)
        self.app.session_state["report_year"] = 2024
        self.app.session_state["report_quarter"] = 3
        self.app.run()
        self.assert_clean()

    def tearDown(self):
        st.cache_resource.clear()
        self.disk.stop()
        self.network.stop()
        self.environment.stop()
        self.temporary.cleanup()
        self.assertEqual(self.network_mock.call_count, 0)

    def csv_bytes(self, selected_attendance=10):
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(self.columns)
        writer.writerows([
            ["2023-11-01", "US East Zone", "Example East", "Foundation Course", 40],
            ["2024-02-01", "US East Zone", "Example East", "Foundation Course", 30],
            ["2024-05-01", "US East Zone", "Example East", "Foundation Course", 20],
            ["2024-05-02", "US West Zone", "Previously Seen", "Foundation Course", 7],
            ["2024-05-03", "Canada", "Count Pending", "Introspection 2", 11],
            ["2024-08-01", "US East Zone", "Example East", "Foundation Course", selected_attendance],
            ["2024-08-02", "Canada", "Count Pending", "Introspection 2", "Not yet confirmed"],
            ["2024-08-03", "US West Zone", "Other Programs", "Unreported activity", 5],
        ])
        return stream.getvalue().encode("utf-8")

    def assert_clean(self):
        self.assertEqual(len(self.app.exception), 0, [item.message for item in self.app.exception])

    def button(self, key=None, label=None):
        return next(item for item in self.app.button if (key is None or item.key == key) and (label is None or item.label == label))

    def widget(self, collection, key):
        return next(item for item in getattr(self.app, collection) if item.key == key)

    def click(self, key=None, label=None):
        self.button(key, label).click().run()
        self.assert_clean()

    def generate(self):
        self.click("analyze_quarter")

    def load_history(self):
        self.click("historical_load")
        return self.app.session_state["historical_summary"]

    def add_expected(self, zone, name):
        self.widget("selectbox", "historical_expected_zone").set_value(zone)
        self.widget("text_input", "historical_expected_name").set_value(name)
        self.click(label="Add expected center")

    def test_history_load_is_explicit_and_cached_with_coverage_and_real_gaps(self):
        original = WorkspaceService.analyze_history
        with patch.object(WorkspaceService, "analyze_history", autospec=True, side_effect=original) as history:
            self.app.run()
            self.assert_clean()
            self.assertEqual(history.call_count, 0)
            self.generate()
            self.assertEqual(history.call_count, 0)
            pptx = self.app.session_state["prepared_downloads"]["pptx"]["data"]
            events = list(self.service.history())
            summary = self.load_history()
            self.assertEqual(history.call_count, 1)
            self.assertEqual(history.call_args.args[1:], (2024, 3))
            self.assertEqual(history.call_args.kwargs, {"quarters": 8})
            self.assertEqual(len(self.app.session_state["historical_data"]["periods"]), 8)
            self.assertEqual(len(self.app.tabs), 4)
            self.assertEqual(summary["trends"]["chart_rows"][-1]["attendance"], None)
            self.assertEqual(summary["trends"]["rows"][-1]["Submitting centers"], 3)
            self.assertEqual(summary["trends"]["rows"][-1]["Approved-program centers"], 2)
            self.assertEqual(summary["center_comparisons"]["eligible_pairs"], 1)
            self.assertEqual(summary["declines"]["rows"][0]["Center"], "Example East")
            self.assertEqual(summary["declines"]["rows"][0]["Change"], -10)
            self.assertEqual(summary["submission_followup"]["basis"], "historical_observation")
            self.assertTrue(any(row["Center"] == "Previously Seen" for row in summary["submission_followup"]["rows"]))
            chart = self.app.get("arrow_vega_lite_chart") or self.app.get("vega_lite_chart")
            self.assertEqual(len(chart), 1)
            spec = json.loads(chart[0].proto.spec)
            self.assertIn("gaps", spec["description"])
            self.assertEqual(spec["layer"][0]["encoding"]["detail"]["field"], "Segment")
            self.assertFalse(spec["layer"][1]["mark"]["filled"])
            self.assertEqual(summary["trends"]["known_chart_rows"][-1]["attendance"], 10)
            self.assertEqual(len(spec["encoding"]["x"]["scale"]["domain"]), 8)
            self.app.run()
            self.widget("selectbox", "historical_zone_filter").set_value("West").run()
            self.assert_clean()
            self.assertEqual(history.call_count, 1)
            self.assertEqual(self.service.history(), events)
            self.assertEqual(self.app.session_state["prepared_downloads"]["pptx"]["data"], pptx)

    def test_expected_roster_accepts_never_seen_centers_without_false_missing_other_programs(self):
        self.generate()
        self.load_history()
        original = WorkspaceService.analyze_history
        pptx = self.app.session_state["prepared_downloads"]["pptx"]["data"]
        with patch.object(WorkspaceService, "analyze_history", autospec=True, side_effect=original) as history:
            self.add_expected("Canada", "Never Seen Center")
            self.add_expected("West", "Other Programs")
            self.assertEqual(history.call_count, 0)
        result = self.app.session_state["historical_summary"]["submission_followup"]
        self.assertEqual(result["basis"], "expected_roster")
        self.assertEqual(result["missing_count"], 1)
        by_name = {row["Center"]: row for row in result["rows"]}
        self.assertEqual(by_name["Never Seen Center"]["Status"], "Missing submission")
        self.assertIn("Submitted other activities", by_name["Other Programs"]["Status"])
        self.assertEqual(self.app.session_state["prepared_downloads"]["pptx"]["data"], pptx)
        self.assertEqual(self.service.status()["decisions"], [])

    def test_count_confirmation_invalidates_history_without_automatic_reload(self):
        self.generate()
        self.load_history()
        semantic = self.app.session_state["report_audit"]["review_items"][0]["semantic_id"]
        self.widget("number_input", "count_value_" + semantic).set_value(2)
        self.widget("text_input", "count_reason_" + semantic).set_value("Synthetic count confirmed for this fixture only.")
        original = WorkspaceService.analyze_history
        with patch.object(WorkspaceService, "analyze_history", autospec=True, side_effect=original) as history:
            self.click(label="Save confirmed count")
            self.assertEqual(history.call_count, 0)
            self.assertNotIn("historical_data", self.app.session_state)
            self.load_history()
            self.assertEqual(history.call_count, 1)
        self.assertEqual(self.app.session_state["historical_summary"]["trends"]["chart_rows"][-1]["attendance"], 12)

    def test_failed_reload_clears_old_views_but_preserves_selected_quarter_report(self):
        self.generate()
        self.load_history()
        before = self.app.session_state["report_audit"]
        with patch.object(WorkspaceService, "analyze_history", side_effect=ValueError("Synthetic history read failure")):
            self.click("historical_load")
        self.assertNotIn("historical_data", self.app.session_state)
        self.assertNotIn("historical_summary", self.app.session_state)
        self.assertEqual(self.app.session_state["report_audit"], before)
        self.assertTrue(any("Synthetic history read failure" in item.value for item in self.app.error))
        self.load_history()
        self.assertNotIn("historical_error", self.app.session_state)

    def test_quarter_and_source_changes_clear_stale_history_and_roster_context(self):
        self.generate()
        self.load_history()
        self.add_expected("Canada", "Never Seen Center")
        self.widget("selectbox", "report_quarter").set_value(2).run()
        self.assert_clean()
        self.assertNotIn("historical_data", self.app.session_state)
        self.generate()
        self.load_history()
        self.assertEqual(self.app.session_state["historical_expected_centers"], [])
        self.add_expected("East", "Another Expected Center")
        self.service.import_source(self.csv_bytes(selected_attendance=15), "updated-history.csv")
        self.app.run()
        self.assert_clean()
        self.assertNotIn("historical_data", self.app.session_state)
        self.assertNotIn("report_audit", self.app.session_state)
        self.generate()
        self.load_history()
        self.assertEqual(self.app.session_state["historical_expected_centers"], [])


if __name__ == "__main__":
    unittest.main()
