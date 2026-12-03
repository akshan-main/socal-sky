"""Password and browser-session isolation tests with controlled synthetic fixtures."""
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


PROJECT = Path(__file__).resolve().parents[1]
SESSION_KEY = "_sky_reports_cloud_session_v1"
PASSWORD = "synthetic-test-password-only"
SOURCE_IDS = {"SKY_REPORT_SHEET_ID": "synthetic-sheet-id", "SKY_REPORT_REFERENCE_ID": "synthetic-reference-id"}


@unittest.skipIf(AppTest is None, "Streamlit AppTest is optional outside the app environment")
class CloudAccessTests(unittest.TestCase):
    def setUp(self):
        import cloud_runtime
        self.runtime = cloud_runtime
        test_root = Path(os.environ.get("SKY_REPORT_TEST_TMPDIR", tempfile.gettempdir()))
        if not test_root.is_dir():
            self.skipTest("Cloud UI fixtures require an existing temporary test folder.")
        self.temporary = tempfile.TemporaryDirectory(prefix="cloud-ui-fixture-", dir=test_root)
        self.root = Path(self.temporary.name)
        self.project = self.root / "project"
        (self.project / "assets").mkdir(parents=True)
        shutil.copy2(PROJECT / "assets/report-template.pptx", self.project / "assets/report-template.pptx")
        mapping = json.loads((PROJECT / "mapping.json").read_text())
        mapping["count_overrides"] = []
        (self.project / "mapping.json").write_text(json.dumps(mapping))
        (self.project / "project.json").write_text(json.dumps({"name": "Synthetic cloud reports", "source": {"sheet_id": "", "reference_presentation_id": ""}}))
        self.columns = [mapping["columns"][field] for field in ("date", "zone", "center", "activity", "participants")]
        self.runtime_tmp = self.root / "runtime"
        self.runtime_tmp.mkdir()
        self.environment = patch.dict(os.environ, {"TMPDIR": str(self.runtime_tmp), "SKY_REPORT_MODE": "cloud", "SKY_REPORT_PROJECT": str(self.project), "SKY_REPORT_WORKSPACE": str(self.root / "must-not-be-created"), "SKY_REPORT_TOKEN": "unrelated-local-launch-token", "SKY_REPORT_ALLOW_TEST_PASSWORD": "0", "SKY_REPORT_PASSWORD": "must-not-be-used-without-test-switch", "STREAMLIT_BROWSER_GATHER_USAGE_STATS": "false"})
        self.environment.start()
        self.temp_setting = patch.object(tempfile, "tempdir", str(self.runtime_tmp))
        self.temp_setting.start()
        st.cache_resource.clear()
        self.apps = []

    def tearDown(self):
        for app in self.apps:
            try:
                app.session_state[SESSION_KEY].close()
            except KeyError:
                pass
        st.cache_resource.clear()
        self.temp_setting.stop()
        self.environment.stop()
        self.temporary.cleanup()

    def new_app(self, *, password=PASSWORD, source_ids=True):
        app = AppTest.from_file(str(PROJECT / "streamlit_app.py"), default_timeout=20)
        if password is not None:
            app.secrets["SKY_REPORT_PASSWORD"] = password
        if source_ids:
            app.secrets.update(SOURCE_IDS)
        self.apps.append(app)
        app.run()
        self.assert_clean(app)
        return app

    def assert_clean(self, app):
        self.assertEqual(len(app.exception), 0, [item.message for item in app.exception])

    def button(self, app, *, key=None, label=None):
        return next(item for item in app.button if (key is None or item.key == key) and (label is None or item.label == label))

    def login(self, app, password=PASSWORD):
        next(item for item in app.text_input if item.key == "_sky_cloud_password").set_value(password)
        self.button(app, label="Open reporting workspace").click().run()
        self.assert_clean(app)

    def csv_bytes(self, attendance):
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(self.columns)
        writer.writerows([
            ["2026-08-01", "US East Zone", "Example East Center", "Foundation Course", attendance],
            ["2026-08-02", "Canada", "Example North Center", "Introspection 2", "3 attendees + 2 helpers"],
        ])
        return stream.getvalue().encode("utf-8")

    def select_fixture_period(self, app):
        next(item for item in app.number_input if item.key == "report_year").set_value(2026).run()
        next(item for item in app.selectbox if item.key == "report_quarter").set_value(3).run()
        self.assert_clean(app)

    def test_missing_password_fails_closed_before_workspace_creation(self):
        with patch.object(self.runtime, "prepare_session", wraps=self.runtime.prepare_session) as prepare:
            app = self.new_app(password="REPLACE_WITH_A_STRONG_SHARED_PASSWORD")
        self.assertEqual(prepare.call_count, 0)
        self.assertNotIn(SESSION_KEY, app.session_state)
        self.assertEqual(len(app.text_input), 0)
        self.assertTrue(any("being prepared" in item.value for item in app.info))
        self.assertFalse((self.root / "must-not-be-created").exists())
        self.assertEqual(list(self.runtime_tmp.iterdir()), [])

    def test_wrong_password_then_correct_password_and_rotation(self):
        with patch.object(self.runtime, "prepare_session", wraps=self.runtime.prepare_session) as prepare:
            app = self.new_app()
            self.login(app, "incorrect-synthetic-password")
            self.assertEqual(prepare.call_count, 0)
            self.assertNotIn(SESSION_KEY, app.session_state)
            self.assertTrue(any("not recognized" in item.value for item in app.error))
            self.login(app)
            self.assertGreaterEqual(prepare.call_count, 1)
        session = app.session_state[SESSION_KEY]
        old_workspace = Path(session.workspace)
        self.assertTrue(old_workspace.is_dir())
        self.assertNotIn("report_audit", app.session_state)
        self.assertTrue(any(item.key == "analyze_quarter" for item in app.button))
        self.assertFalse(any("launcher" in item.value.lower() for item in app.info))
        self.assertEqual(app.session_state["_sky_cloud_password"], "")
        app.secrets["SKY_REPORT_PASSWORD"] = "rotated-synthetic-password"
        app.run()
        self.assert_clean(app)
        self.assertNotIn(SESSION_KEY, app.session_state)
        self.assertFalse(old_workspace.exists())
        self.assertTrue(any(item.key == "_sky_cloud_password" for item in app.text_input))

    def test_missing_source_ids_stops_before_allocating_a_session(self):
        with patch.object(self.runtime, "prepare_session", wraps=self.runtime.prepare_session) as prepare:
            app = self.new_app(source_ids=False)
            self.login(app)
        self.assertEqual(prepare.call_count, 0)
        self.assertNotIn(SESSION_KEY, app.session_state)
        self.assertTrue(any("not been connected" in item.value for item in app.info))
        self.assertEqual(list(self.runtime_tmp.iterdir()), [])

    def test_hosted_entrypoint_cannot_use_the_local_test_password_fallback(self):
        script = "import runpy\nrunpy.run_path(" + repr(str(PROJECT / "streamlit_app.py")) + ", run_name='__main__', init_globals={'_SKY_REPORT_CLOUD_ENTRY': True})\n"
        with patch.dict(os.environ, {"SKY_REPORT_ALLOW_TEST_PASSWORD": "1", "SKY_REPORT_PASSWORD": PASSWORD}):
            with patch.object(self.runtime, "prepare_session", wraps=self.runtime.prepare_session) as prepare:
                app = AppTest.from_string(script, default_timeout=20)
                app.secrets.update(SOURCE_IDS)
                self.apps.append(app)
                app.run()
                self.assert_clean(app)
        self.assertEqual(prepare.call_count, 0)
        self.assertEqual(len(app.text_input), 0)
        self.assertTrue(any("being prepared" in item.value for item in app.info))

    def test_two_signed_in_browser_sessions_do_not_share_sources_or_decisions(self):
        from service import WorkspaceService
        first, second = self.new_app(), self.new_app()
        self.login(first)
        self.login(second)
        first_session, second_session = first.session_state[SESSION_KEY], second.session_state[SESSION_KEY]
        self.assertNotEqual(first_session.session_id, second_session.session_id)
        self.assertNotEqual(first_session.workspace, second_session.workspace)
        first_service = WorkspaceService(first_session.project_dir, first_session.workspace)
        second_service = WorkspaceService(second_session.project_dir, second_session.workspace)
        first_service.import_source(self.csv_bytes(10), "example-a.csv")
        first.run()
        second.run()
        self.assert_clean(first)
        self.assert_clean(second)
        self.assertFalse(self.button(first, key="analyze_quarter").disabled)
        self.assertTrue(self.button(second, key="analyze_quarter").disabled)
        self.assertEqual(second_service.history(), [])
        second_service.import_source(self.csv_bytes(20), "example-b.csv")
        second.run()
        self.select_fixture_period(first)
        self.select_fixture_period(second)
        self.button(first, key="analyze_quarter").click().run()
        self.button(second, key="analyze_quarter").click().run()
        self.assert_clean(first)
        self.assert_clean(second)
        self.assertEqual(first.session_state["report_audit"]["provisional_totals"]["participants"], 10)
        self.assertEqual(second.session_state["report_audit"]["provisional_totals"]["participants"], 20)
        identity = first.session_state["report_audit"]["review_items"][0]["semantic_id"]
        next(item for item in first.number_input if item.key == "count_value_" + identity).set_value(3)
        next(item for item in first.text_input if item.key == "count_reason_" + identity).set_value("Synthetic fixture confirmation: three attendees only.")
        self.button(first, label="Save confirmed count").click().run()
        self.assert_clean(first)
        self.assertEqual(first.session_state["report_audit"]["totals"]["participants"], 13)
        with patch("app_server.shutil.disk_usage", return_value=SimpleNamespace(free=512 * 1024**2)):
            self.button(first, key="prepare_pptx").click().run()
        self.assert_clean(first)
        self.assertEqual(len(first.error), 0, [item.value for item in first.error])
        prepared = first.session_state["prepared_downloads"]["pptx"]
        self.assertTrue(prepared["data"].startswith(b"PK"))
        self.assertTrue(prepared["name"].startswith("center-activity-report-2026-Q3-"))
        self.assertTrue(prepared["name"].endswith(".pptx"))
        self.assertNotIn("review", prepared["name"])
        second.run()
        self.assert_clean(second)
        self.assertEqual(second_service.status()["decisions"], [])
        self.assertEqual(second.session_state["report_audit"]["provisional_totals"]["participants"], 20)
        first_workspace = Path(first_session.workspace)
        self.button(first, key="cloud_sign_out").click().run()
        self.assert_clean(first)
        self.assertNotIn(SESSION_KEY, first.session_state)
        self.assertFalse(first_workspace.exists())
        self.assertTrue(Path(second_session.workspace).is_dir())
        self.assertEqual(os.environ["SKY_REPORT_WORKSPACE"], str(self.root / "must-not-be-created"))

    def test_expired_session_clears_old_analysis_and_downloads(self):
        from service import WorkspaceService
        app = self.new_app()
        self.login(app)
        old_session = app.session_state[SESSION_KEY]
        old_workspace = Path(old_session.workspace)
        WorkspaceService(old_session.project_dir, old_session.workspace).import_source(self.csv_bytes(10), "example.csv")
        app.run()
        self.select_fixture_period(app)
        self.button(app, key="analyze_quarter").click().run()
        self.button(app, key="prepare_centers_csv").click().run()
        self.assertIn("centers_csv", app.session_state["prepared_downloads"])
        old_session.last_used_monotonic -= old_session.idle_ttl_seconds + 1
        app.run()
        self.assert_clean(app)
        self.assertNotEqual(app.session_state[SESSION_KEY].session_id, old_session.session_id)
        self.assertFalse(old_workspace.exists())
        self.assertNotIn("report_audit", app.session_state)
        self.assertNotIn("prepared_downloads", app.session_state)
        self.assertTrue(self.button(app, key="analyze_quarter").disabled)


if __name__ == "__main__":
    unittest.main()
