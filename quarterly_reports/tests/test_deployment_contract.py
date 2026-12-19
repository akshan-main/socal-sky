"""Read-only privacy/isolation checks for an assembled public cloud package.

Set SKY_REPORT_DEPLOY_DIR to the quarterly_reports directory after assembly.
These tests inspect the publication candidate, never any user-uploaded source.
"""

import ast
import json
import os
from pathlib import Path
import re
import unittest
import zipfile
from xml.etree import ElementTree as ET


ALLOWED = {
    "cloud_app.py", "cloud_runtime.py", "streamlit_app.py", "engine.py", "report_summary.py",
    "service.py", "app_server.py", "portable_pptx.py", "reconciliation.py", "history_analysis.py",
    "requirements.txt", "mapping.json", "project.json", "README.md",
    "DEPLOYMENT.md", ".gitignore", ".streamlit/config.toml",
    ".streamlit/secrets.example.toml",
    "assets/report-template.pptx", "__init__.py",
    "tests/__init__.py", "tests/test_cloud_runtime.py", "tests/test_engine.py",
    "tests/test_portable_pptx.py", "tests/test_service.py",
    "tests/test_streamlit_app.py", "tests/test_app_server.py",
    "tests/test_reconciliation.py", "tests/test_streamlit_cloud_ui.py",
    "tests/test_deployment_contract.py", "tests/test_report_summary.py", "tests/test_history_analysis.py",
    "tests/test_streamlit_history_ui.py",
}
REQUIRED = {"cloud_app.py", "cloud_runtime.py", "streamlit_app.py", "engine.py", "report_summary.py", "history_analysis.py", "service.py", "app_server.py", "portable_pptx.py", "requirements.txt", "mapping.json", "assets/report-template.pptx"}
PRIVATE_PATH_PATTERNS = (
    ("creator home path", re.compile(r"/(?:Users|home)/[^/\s\"']+", re.I)),
    ("local external-drive path", re.compile(r"/" + "Volumes" + r"/[^/\n\r\"']+", re.I)),
    ("Codex dependency path", re.compile(r"\.cache/" + "codex-runtimes", re.I)),
)
XML_NS = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main", "p": "http://schemas.openxmlformats.org/presentationml/2006/main"}


@unittest.skipUnless(os.environ.get("SKY_REPORT_DEPLOY_DIR"), "Set SKY_REPORT_DEPLOY_DIR to audit the assembled public package")
class DeploymentContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ["SKY_REPORT_DEPLOY_DIR"]).resolve()
        if not cls.root.is_dir():
            raise AssertionError("The public deployment candidate directory does not exist")
        cls.files = {str(path.relative_to(cls.root)): path for path in cls.root.rglob("*") if path.is_file()}
        local_settings = json.loads((Path(__file__).resolve().parents[1] / "project.json").read_text())
        cls.private_values = [value for key, value in local_settings.get("source", {}).items() if key in ("sheet_id", "reference_presentation_id", "email_message_id") and value]
        # Publication operators can supply their private audit list without
        # committing any person's name, response or identifier into this test.
        supplied = json.loads(os.environ.get("SKY_REPORT_PRIVATE_VALUES_JSON", "[]"))
        if not isinstance(supplied, list) or any(not isinstance(value, str) for value in supplied):
            raise AssertionError("SKY_REPORT_PRIVATE_VALUES_JSON must contain a JSON list of private strings")
        cls.private_values.extend(value for value in supplied if value)

    def assert_public_text(self, text, location):
        for label, pattern in PRIVATE_PATH_PATTERNS:
            if pattern.search(text):
                self.fail(f"A {label} remains in {location}")
        for value in self.private_values:
            if value.casefold() in text.casefold():
                self.fail(f"A private value from the publication audit inputs remains in {location}")

    def test_candidate_contains_only_the_reporting_allowlist(self):
        self.assertTrue(REQUIRED <= self.files.keys(), "Required portable reporting files are missing")
        self.assertEqual(set(self.files) - ALLOWED, set(), "Unexpected files would be published")
        self.assertTrue(all(not path.is_symlink() for path in self.root.rglob("*")), "Publication must not follow symlinks to local/private files")
        self.assertLess(sum(path.stat().st_size for path in self.files.values()), 5 * 1024**2, "Unexpectedly large candidate; inspect for runtime/model/data artifacts")

    def test_entrypoint_has_its_own_pinned_streamlit_dependency(self):
        lines = [line.split("#", 1)[0].strip() for line in self.files["requirements.txt"].read_text().splitlines()]
        lines = [line for line in lines if line]
        self.assertEqual(len(lines), 1, "The reporting app should install only its pinned Streamlit dependency")
        self.assertRegex(lines[0], r"^streamlit==[0-9]+\.[0-9]+\.[0-9]+$")
        self.assertFalse(any((self.root / name).exists() for name in ("uv.lock", "Pipfile", "environment.yml", "environment.yaml", "pyproject.toml")), "Competing dependency managers would change Cloud dependency selection")

    def test_cloud_configuration_requires_only_the_two_source_identifiers(self):
        expected = {"SKY_REPORT_SHEET_ID", "SKY_REPORT_REFERENCE_ID"}
        tree = ast.parse(self.files["streamlit_app.py"].read_text(encoding="utf-8"))
        requested = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "cloud_secret":
                self.assertTrue(node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str), "Cloud settings must use explicit source identifiers")
                requested.add(node.args[0].value)
        self.assertEqual(requested, expected, "Opening the cloud workspace must require only its two source identifiers")
        example = self.files[".streamlit/secrets.example.toml"].read_text(encoding="utf-8")
        configured = set(re.findall(r"^([A-Z][A-Z0-9_]*)\s*=", example, re.M))
        self.assertEqual(configured, expected, "The configuration example must contain only its two source identifiers")

    def test_public_text_excludes_private_source_records_and_source_ids(self):
        for name, path in self.files.items():
            if path.suffix in (".py", ".json", ".md", ".txt", ".toml"):
                self.assert_public_text(path.read_text(encoding="utf-8"), name)

    def test_modules_do_not_import_the_old_ml_pipeline_or_set_session_paths_globally(self):
        forbidden = {"torch", "tensorflow", "transformers", "whisper", "whisperx", "faster_whisper", "sentence_transformers", "colab_socal", "src", "scripts"}
        for name, path in self.files.items():
            if path.suffix != ".py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=name)
            imports = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.update(alias.name.split(".", 1)[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    imports.add((node.module or "").split(".", 1)[0])
                elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Attribute) and isinstance(target.value.value, ast.Name) and target.value.value.id == "os" and target.value.attr == "environ":
                            key = target.slice.value if isinstance(target.slice, ast.Constant) else None
                            self.assertNotIn(key, ("SKY_REPORT_WORKSPACE", "SKY_REPORT_PROJECT"), f"Per-session paths must not be stored in process-global environment: {name}")
            self.assertEqual(imports & forbidden, set(), f"The public reporting package imports the old ML pipeline: {name}")

    def test_template_is_scrubbed_including_notes_and_package_metadata(self):
        path = self.files["assets/report-template.pptx"]
        with zipfile.ZipFile(path) as archive:
            self.assertFalse(any(name.startswith(("ppt/embeddings/", "customXml/")) or "thumbnail" in name.casefold() for name in archive.namelist()), "The public template must not contain hidden source workbooks, custom data or report thumbnails")
            for name in archive.namelist():
                if name.endswith((".xml", ".rels")):
                    text = archive.read(name).decode("utf-8-sig")
                    self.assert_public_text(text, "template " + name)
                    self.assertNotRegex(text, r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "An email address remains inside the public template")
            slide_names = [name for name in archive.namelist() if re.fullmatch(r"ppt/slides/slide[0-9]+\.xml", name)]
            self.assertEqual(len(slide_names), 4)
            for name in slide_names:
                root = ET.fromstring(archive.read(name))
                tables = root.findall(".//a:tbl", XML_NS)
                self.assertEqual(len(tables), 1, "The publication template must retain native editable tables")
                rows = tables[0].findall("a:tr", XML_NS)
                summary = len(rows) == 8
                for row in rows[2 if summary else 1:]:
                    for cell in row.findall("a:tc", XML_NS)[2 if summary else 1:6 if summary else 7]:
                        value = "".join(item.text or "" for item in cell.findall(".//a:t", XML_NS)).strip()
                        self.assertIn(value, ("", "0", "—", "-"), "A real count or unresolved source value remains in the publication template")
                for identity in root.findall(".//p:cNvPr", XML_NS):
                    self.assertNotEqual(identity.get("name"), "Data issue", "An actual source-review bracket remains in the publication template")


if __name__ == "__main__":
    unittest.main()
