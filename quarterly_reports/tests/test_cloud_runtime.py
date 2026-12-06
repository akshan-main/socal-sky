"""Anonymous cloud-session tests use controlled temporary fixture storage."""
import gc
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import warnings

import cloud_runtime
from service import WorkspaceService


ADMIN_IDS = {"sheet_id": "administrator_sheet_id", "reference_presentation_id": "administrator_reference_id"}


class CloudRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="gopal-cloud-test-")
        self.root = Path(self.temporary.name).resolve()
        self.project = self.root / "public-project"
        (self.project / "assets").mkdir(parents=True)
        self.tmp = self.root / "controlled-tmp"
        self.tmp.mkdir()
        self.environment = patch.dict(os.environ, {"TMPDIR": str(self.tmp)})
        self.environment.start()
        settings = {"name": "SKY Reports", "version": "fixture", "source": {"sheet_id": "", "reference_presentation_id": "", "private_email": "must-not-copy@example.invalid"}, "storage": {"runtime_root": "/not/a/cloud/path"}, "context": {"private_note": "not for cloud"}, "report": {"zones": ["East zone", "West zone", "Canada"], "activities": ["Foundation"]}}
        mapping = {"sheet_name": "Sheet1", "header_row": 1, "row_grain": "event", "columns": {"date": "Date", "zone": "Zone", "center": "Center", "activity": "Program", "participants": "Attendance"}, "zone_map": {}, "activity_map": {}, "count_overrides": [{"private": "must not copy"}], "private_metadata": "not copied"}
        (self.project / "project.json").write_text(json.dumps(settings))
        (self.project / "mapping.json").write_text(json.dumps(mapping))
        (self.project / "assets/report-template.pptx").write_bytes(b"synthetic template fixture")
        (self.project / "private-source-email.txt").write_text("must not copy")
        self.states = []

    def tearDown(self):
        for state in self.states:
            try:
                cloud_runtime.close_session(state)
            except cloud_runtime.CloudRuntimeError:
                pass
        self.environment.stop()
        self.temporary.cleanup()

    def state(self):
        value = {}
        self.states.append(value)
        return value

    def prepare(self, state=None, ids=None, **kwargs):
        return cloud_runtime.prepare_session(self.project, state if state is not None else self.state(), ADMIN_IDS if ids is None else ids, **kwargs)

    def test_anonymous_browser_reruns_reuse_one_session_and_browsers_are_isolated(self):
        first_state, second_state = self.state(), self.state()
        first = self.prepare(first_state)
        repeated = self.prepare(first_state)
        second = self.prepare(second_state)
        self.assertIs(first, repeated)
        self.assertNotEqual(first.workspace, second.workspace)
        self.assertNotEqual(first.session_id, second.session_id)
        self.assertNotEqual(first.token, second.token)
        self.assertTrue(first.workspace.is_relative_to(self.tmp))
        (first.workspace / "private.txt").write_text("first browser only")
        self.assertFalse((second.workspace / "private.txt").exists())

    def test_private_project_is_minimal_and_service_can_boot_without_local_environment(self):
        session = self.prepare()
        settings = json.loads((session.project_dir / "project.json").read_text())
        self.assertEqual(settings["source"]["sheet_id"], ADMIN_IDS["sheet_id"])
        self.assertTrue(settings["source"]["sheet_url"].startswith("https://docs.google.com/spreadsheets/d/"))
        self.assertNotIn("context", settings)
        self.assertNotIn("private_email", settings["source"])
        copied_mapping = json.loads((session.project_dir / "mapping.json").read_text())
        self.assertEqual(copied_mapping["count_overrides"], [])
        self.assertNotIn("private_metadata", copied_mapping)
        self.assertEqual({str(path.relative_to(session.project_dir)) for path in session.project_dir.rglob("*") if path.is_file() and not path.name.startswith("._")}, {"project.json", "mapping.json", "assets/report-template.pptx"})
        with patch.dict(os.environ, {}, clear=True):
            service = WorkspaceService(session.project_dir, session.workspace)
            self.assertEqual(service.status()["status"], "source_required")
        self.assertTrue(session.ephemeral)

    def test_missing_invalid_or_url_ids_fail_before_temporary_allocation(self):
        invalid = [{}, {"sheet_id": "missing_reference"}, {**ADMIN_IDS, "sheet_id": "https://docs.google.com/spreadsheets/d/anything"}, {**ADMIN_IDS, "reference_presentation_id": "../../private"}, {**ADMIN_IDS, "extra": "visitor_url"}, {**ADMIN_IDS, "sheet_id": "REPLACE_WITH_THE_ACTIVITY_SHEET_ID"}]
        for identifiers in invalid:
            with self.subTest(identifiers=identifiers):
                with patch.object(cloud_runtime.tempfile, "TemporaryDirectory") as allocate:
                    with self.assertRaises(cloud_runtime.CloudSetupError):
                        self.prepare(ids=identifiers)
                    allocate.assert_not_called()

    def test_administrator_source_rotation_replaces_and_closes_old_workspace(self):
        state = self.state()
        first = self.prepare(state)
        old = first.workspace
        rotated = self.prepare(state, {**ADMIN_IDS, "sheet_id": "rotated_administrator_sheet"})
        self.assertNotEqual(rotated.session_id, first.session_id)
        self.assertFalse(old.exists())
        self.assertTrue(first.closed)
        self.assertTrue(rotated.workspace.is_dir())

    def test_idle_ttl_cleanup_closes_only_expired_managed_session(self):
        with patch.object(cloud_runtime.time, "monotonic", return_value=100):
            first = self.prepare(idle_ttl_seconds=10)
        with patch.object(cloud_runtime.time, "monotonic", return_value=105):
            second = self.prepare(idle_ttl_seconds=10)
        unrelated = self.tmp / "unrelated"
        unrelated.mkdir()
        (unrelated / "keep.txt").write_text("keep")
        removed = cloud_runtime.cleanup_expired_sessions(now=111)
        self.assertEqual(removed, 1)
        self.assertFalse(first.workspace.exists())
        self.assertTrue(second.workspace.exists())
        self.assertEqual((unrelated / "keep.txt").read_text(), "keep")

    def test_session_reset_is_idempotent_and_garbage_collection_cleans_temp(self):
        state = self.state()
        session = self.prepare(state)
        path = session.workspace
        cloud_runtime.close_session(state)
        cloud_runtime.close_session(state)
        self.assertNotIn(cloud_runtime.SESSION_STATE_KEY, state)
        self.assertFalse(path.exists())
        state2 = {}
        session2 = self.prepare(state2)
        path2 = session2.workspace
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            del session2
            state2.clear()
            gc.collect()
        self.assertFalse(path2.exists())

    def test_changed_ownership_marker_is_not_deleted(self):
        state = self.state()
        session = self.prepare(state)
        marker = session.workspace / cloud_runtime.MARKER_NAME
        marker.write_text('{"application":"another owner"}')
        retained = session.workspace / "keep.txt"
        retained.write_text("preserve")
        with self.assertRaisesRegex(cloud_runtime.CloudRuntimeError, "ownership"):
            cloud_runtime.close_session(state)
        self.assertEqual(retained.read_text(), "preserve")

    def test_missing_template_and_symlink_escape_do_not_leave_session_directory(self):
        template = self.project / "assets/report-template.pptx"
        template.unlink()
        before = set(self.tmp.iterdir())
        with self.assertRaises(cloud_runtime.CloudSetupError):
            self.prepare()
        self.assertEqual(set(self.tmp.iterdir()), before)
        outside = self.root / "outside.pptx"
        outside.write_bytes(b"do not copy")
        try:
            template.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("Symlinks unavailable on this platform")
        with self.assertRaises(cloud_runtime.CloudSetupError):
            self.prepare()
        self.assertEqual(set(self.tmp.iterdir()), before)

    def test_preparation_does_not_change_global_environment(self):
        before = dict(os.environ)
        self.prepare()
        self.assertEqual(dict(os.environ), before)


if __name__ == "__main__":
    unittest.main()
