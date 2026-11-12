"""Portable renderer tests. Use GOPAL_TEST_TMPDIR to keep fixture files on SSD."""

from copy import deepcopy
from datetime import date, datetime, timezone
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from xml.etree import ElementTree as ET

from portable_pptx import A, P, R, REL, CT, NS, EMU, PortableReportError, render_report


def native_text(shape_name, value, identity=2, top=10, body_type=None):
    shape = ET.Element(f"{{{P}}}sp")
    nv = ET.SubElement(shape, f"{{{P}}}nvSpPr")
    ET.SubElement(nv, f"{{{P}}}cNvPr", {"id": str(identity), "name": shape_name})
    ET.SubElement(nv, f"{{{P}}}cNvSpPr")
    props = ET.SubElement(nv, f"{{{P}}}nvPr")
    if body_type: ET.SubElement(props, f"{{{P}}}ph", {"type": body_type})
    properties = ET.SubElement(shape, f"{{{P}}}spPr")
    transform = ET.SubElement(properties, f"{{{A}}}xfrm")
    ET.SubElement(transform, f"{{{A}}}off", {"x": "95250", "y": str(top * EMU)})
    ET.SubElement(transform, f"{{{A}}}ext", {"cx": str(855 * EMU), "cy": str(52 * EMU)})
    body = ET.SubElement(shape, f"{{{P}}}txBody")
    ET.SubElement(body, f"{{{A}}}bodyPr"); ET.SubElement(body, f"{{{A}}}lstStyle")
    paragraph = ET.SubElement(body, f"{{{A}}}p"); run = ET.SubElement(paragraph, f"{{{A}}}r")
    style = ET.SubElement(run, f"{{{A}}}rPr", {"sz": "1200", "b": "0"})
    ET.SubElement(style, f"{{{A}}}latin", {"typeface": "Arial"})
    ET.SubElement(run, f"{{{A}}}t").text = value
    return shape


def slide_xml(index):
    root = ET.Element(f"{{{P}}}sld")
    canvas = ET.SubElement(root, f"{{{P}}}cSld"); tree = ET.SubElement(canvas, f"{{{P}}}spTree")
    title = "SKY North America – Operations Dashboard" if index == 1 else ["", "", "East zone", "West zone", "Canada"][index] + " – Center attendance"
    tree.append(native_text("Title" if index == 1 else "zone-title", title))
    tree.append(native_text("reporting-period", "Q3 2026 reporting period", 3))
    tree.append(native_text("Footer" if index == 1 else "zone-footer", "Submitted attendance. Updated 2026-10-29", 4, 478))
    frame = ET.SubElement(tree, f"{{{P}}}graphicFrame")
    transform = ET.SubElement(frame, f"{{{P}}}xfrm")
    ET.SubElement(transform, f"{{{A}}}off", {"x": str(28 * EMU), "y": str(82 * EMU)})
    ET.SubElement(transform, f"{{{A}}}ext", {"cx": str(812 * EMU), "cy": str(200 * EMU)})
    graphic = ET.SubElement(frame, f"{{{A}}}graphic"); data = ET.SubElement(graphic, f"{{{A}}}graphicData")
    table = ET.SubElement(data, f"{{{A}}}tbl"); ET.SubElement(table, f"{{{A}}}tblPr")
    grid = ET.SubElement(table, f"{{{A}}}tblGrid")
    for width in [300, 100, 100, 70, 70, 70, 102]: ET.SubElement(grid, f"{{{A}}}gridCol", {"w": str(width * EMU)})
    for number in range(8 if index == 1 else 3):
        row = ET.SubElement(table, f"{{{A}}}tr", {"h": str(46 * EMU)})
        for column in range(7):
            cell = ET.SubElement(row, f"{{{A}}}tc")
            body = ET.SubElement(cell, f"{{{A}}}txBody")
            ET.SubElement(body, f"{{{A}}}bodyPr"); ET.SubElement(body, f"{{{A}}}lstStyle")
            paragraph = ET.SubElement(body, f"{{{A}}}p"); ET.SubElement(paragraph, f"{{{A}}}pPr", {"algn": "l" if column == 0 else "ctr"})
            run = ET.SubElement(paragraph, f"{{{A}}}r"); style = ET.SubElement(run, f"{{{A}}}rPr", {"sz": "1000", "b": "1" if number in (0, 2) else "0"})
            ET.SubElement(style, f"{{{A}}}latin", {"typeface": "Arial"}); ET.SubElement(run, f"{{{A}}}t").text = "Template"
            props = ET.SubElement(cell, f"{{{A}}}tcPr", {"marL": "76200", "marR": "76200", "marT": "57150", "marB": "57150"})
            fill = ET.SubElement(props, f"{{{A}}}solidFill"); ET.SubElement(fill, f"{{{A}}}srgbClr", {"val": "CDD4EA"})
    return ET.tostring(root)


def template_fixture(path):
    presentation = ET.Element(f"{{{P}}}presentation"); ids = ET.SubElement(presentation, f"{{{P}}}sldIdLst")
    relationships = ET.Element(f"{{{REL}}}Relationships")
    content = ET.Element(f"{{{CT}}}Types")
    parts = {"ppt/slideLayouts/slideLayout1.xml": b"<layout/>", "ppt/theme/theme1.xml": b"<theme>KEEP EXACT THEME</theme>", "ppt/media/logo.png": b"preserved-logo-bytes"}
    for index in range(1, 5):
        ET.SubElement(ids, f"{{{P}}}sldId", {"id": str(255 + index), f"{{{R}}}id": f"rId{index}"})
        ET.SubElement(relationships, f"{{{REL}}}Relationship", {"Id": f"rId{index}", "Type": R + "/slide", "Target": f"slides/slide{index}.xml"})
        for part, kind in ((f"ppt/slides/slide{index}.xml", "slide"), (f"ppt/notesSlides/notesSlide{index}.xml", "notesSlide")):
            ET.SubElement(content, f"{{{CT}}}Override", {"PartName": "/" + part, "ContentType": f"application/vnd.openxmlformats-officedocument.presentationml.{kind}+xml"})
        parts[f"ppt/slides/slide{index}.xml"] = slide_xml(index)
        rels = ET.Element(f"{{{REL}}}Relationships")
        ET.SubElement(rels, f"{{{REL}}}Relationship", {"Id": "rIdLayout", "Type": R + "/slideLayout", "Target": "../slideLayouts/slideLayout1.xml"})
        ET.SubElement(rels, f"{{{REL}}}Relationship", {"Id": "rIdNotes", "Type": R + "/notesSlide", "Target": f"../notesSlides/notesSlide{index}.xml"})
        parts[f"ppt/slides/_rels/slide{index}.xml.rels"] = ET.tostring(rels)
        notes = ET.Element(f"{{{P}}}notes"); tree = ET.SubElement(ET.SubElement(notes, f"{{{P}}}cSld"), f"{{{P}}}spTree")
        tree.append(native_text("Notes", "Old source count", body_type="body"))
        parts[f"ppt/notesSlides/notesSlide{index}.xml"] = ET.tostring(notes)
        rels = ET.Element(f"{{{REL}}}Relationships")
        ET.SubElement(rels, f"{{{REL}}}Relationship", {"Id": "rIdSlide", "Type": R + "/slide", "Target": f"../slides/slide{index}.xml"})
        parts[f"ppt/notesSlides/_rels/notesSlide{index}.xml.rels"] = ET.tostring(rels)
    ET.SubElement(presentation, f"{{{P}}}sldSz", {"cx": "9144000", "cy": "5143500"})
    parts["ppt/presentation.xml"] = ET.tostring(presentation)
    parts["ppt/_rels/presentation.xml.rels"] = ET.tostring(relationships)
    parts["[Content_Types].xml"] = ET.tostring(content)
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in parts.items(): archive.writestr(name, data)


def analysis_fixture(center_count=1, review=False):
    rows = [{"zone": "East zone", "center": f"Center {index:02d} Exact Source Name", "activity": "Foundation", "participants": index + 1, "source_rows": []} for index in range(center_count)]
    total = sum(row["participants"] for row in rows)
    result = {"status": "ready", "conservation": {"passed": True}, "period": {"year": 2027, "quarter": 1}, "center_rows": rows, "zone_totals": [{"zone": "East zone", "activity": "Foundation", "participants": total}], "totals": {"participants": total}, "source": {"sha256": "source-hash"}, "source_url": "https://example.test/source"}
    if review:
        result.update({"status": "blocked", "review": True, "provisional_center_rows": result.pop("center_rows"), "provisional_zone_totals": result.pop("zone_totals"), "provisional_totals": result.pop("totals"), "review_items": [{"source_row": 34, "zone": "Canada", "center": "Calgary Full Exact Center Name", "activity": "Introspection 2", "raw_count": "3 participants + 2 volunteers"}], "blockers": [{"code": "invalid_source_row", "message": "Invalid participants count", "source": {"row_number": 34}}]})
    return result


class PortablePptxTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="portable-report-test-", dir=os.environ.get("GOPAL_TEST_TMPDIR"))
        self.root = Path(self.directory.name)
        self.template = self.root / "approved.pptx"; template_fixture(self.template)
        self.output = self.root / "report.pptx"

    def tearDown(self):
        self.directory.cleanup()

    def render(self, analysis=None):
        return render_report(analysis or analysis_fixture(), self.template, self.output, reporting_date=date(2026, 12, 5))

    def test_native_tables_dates_and_unchanged_artwork(self):
        original = hashlib.sha256(self.template.read_bytes()).hexdigest()
        result = self.render()
        self.assertEqual(result["slide_count"], 4); self.assertEqual(result["known_attendance"], 1)
        with zipfile.ZipFile(self.output) as archive:
            self.assertEqual(archive.read("ppt/media/logo.png"), b"preserved-logo-bytes")
            self.assertEqual(archive.read("ppt/theme/theme1.xml"), b"<theme>KEEP EXACT THEME</theme>")
            for index in range(1, 5):
                root = ET.fromstring(archive.read(f"ppt/slides/slide{index}.xml"))
                self.assertEqual(len(root.findall(".//a:tbl", NS)), 1)
                self.assertIn("Q1 2027", " ".join(t.text or "" for t in root.findall(".//a:t", NS)))
                self.assertIn("2026-12-05", " ".join(t.text or "" for t in root.findall(".//a:t", NS)))
        self.assertEqual(hashlib.sha256(self.template.read_bytes()).hexdigest(), original)

    def test_pending_stays_review_and_raw_count_is_in_native_notes(self):
        result = self.render(analysis_fixture(review=True))
        self.assertEqual(result["status"], "needs_count_review")
        with zipfile.ZipFile(self.output) as archive:
            canada = ET.fromstring(archive.read("ppt/slides/slide4.xml"))
            cells = canada.findall(".//a:tbl/a:tr", NS)[1].findall("a:tc", NS)
            self.assertEqual("".join(cells[4].itertext()), "Pending")
            self.assertEqual("".join(cells[6].itertext()), "Pending")
            self.assertIn("Data issue", archive.read("ppt/slides/slide4.xml").decode())
            for run in canada.findall(".//a:rPr", NS):
                names = [child.tag.rsplit("}", 1)[-1] for child in run]
                if "solidFill" in names:
                    self.assertTrue(all(names.index("solidFill") < names.index(font) for font in ("latin", "ea", "cs") if font in names))
            notes = archive.read("ppt/notesSlides/notesSlide4.xml").decode()
            self.assertIn("3 participants + 2 volunteers", notes)
            self.assertIn("Calgary Full Exact Center Name", notes)
            self.assertIn('b="1"', notes); self.assertIn("buChar", notes)

    def test_pagination_relationships_and_full_identifiers(self):
        analysis = analysis_fixture(center_count=17)
        analysis["center_rows"][0]["center"] = "Exact & Full <Center> Identifier With Several Words and an UnbrokenIdentifier012345678901234567890"
        result = self.render(analysis)
        self.assertGreater(result["slide_count"], 4)
        names = [center for page in result["pages"] for center in page["centers"]]
        self.assertEqual(sorted(names), sorted(row["center"] for row in analysis["center_rows"]))
        self.assertEqual(sum(page["known_attendance"] for page in result["pages"]), result["known_attendance"])
        with zipfile.ZipFile(self.output) as archive:
            presentation = ET.fromstring(archive.read("ppt/presentation.xml"))
            self.assertEqual(len(presentation.find("p:sldIdLst", NS)), result["slide_count"])
            notes = " ".join(archive.read(n).decode() for n in archive.namelist() if n.startswith("ppt/notesSlides/notesSlide") and n.endswith(".xml"))
            self.assertIn("Exact &amp; Full &lt;Center&gt;", notes)
            self.assertIn("Page attendance", " ".join(archive.read(n).decode() for n in archive.namelist() if n.startswith("ppt/slides/slide") and n.endswith(".xml")))
            # Every cloned notes relationship points back to its own slide.
            for name in archive.namelist():
                if not name.startswith("ppt/slides/_rels/"): continue
                slide_number = name.split("slide")[-1].split(".")[0]
                root = ET.fromstring(archive.read(name))
                note = next(e.get("Target").lstrip("/") for e in root if e.get("Type").endswith("/notesSlide"))
                note_rel = "ppt/notesSlides/_rels/" + note.split("/")[-1] + ".rels"
                back = next(e.get("Target") for e in ET.fromstring(archive.read(note_rel)) if e.get("Type").endswith("/slide"))
                self.assertEqual(back, f"/ppt/slides/slide{slide_number}.xml")

    def test_final_refuses_unresolved_or_unreconciled_data(self):
        unresolved = analysis_fixture(review=True); unresolved["review"] = False
        with self.assertRaises(PortableReportError): self.render(unresolved)
        bad = analysis_fixture(); bad["zone_totals"][0]["participants"] = 2
        with self.assertRaises(PortableReportError): self.render(bad)
        self.assertFalse(self.output.exists())

    def test_realistic_word_wrapping_keeps_names_whole_and_native_frames_consistent(self):
        names = ["Synthetic North Center - Alexandria Sample", "Synthetic South Center - Christopher Example", "Synthetic West Society - Sample Coordinator and Alexandropoulos Testerson", "Synthetic Example Center - Alexandropoulos Sample"]
        analysis = analysis_fixture(center_count=0)
        analysis["center_rows"] = [{"zone": "West zone", "center": name, "activity": "Foundation", "participants": 1} for name in names]
        analysis["zone_totals"] = [{"zone": "West zone", "activity": "Foundation", "participants": 4}]
        analysis["totals"] = {"participants": 4}
        result = self.render(analysis)
        self.assertEqual(result["slide_count"], 4)
        with zipfile.ZipFile(self.output) as archive:
            root = ET.fromstring(archive.read("ppt/slides/slide3.xml"))
            lines = [item.text or "" for item in root.findall(".//a:t", NS)]
            self.assertTrue(any("Alexandropoulos" in line for line in lines))
            for index in range(1, 5):
                root = ET.fromstring(archive.read(f"ppt/slides/slide{index}.xml"))
                frame = root.find("p:cSld/p:spTree/p:graphicFrame", NS)
                table = frame.find(".//a:tbl", NS)
                extent = frame.find("p:xfrm/a:ext", NS); offset = frame.find("p:xfrm/a:off", NS)
                self.assertEqual(int(extent.get("cx")), sum(int(col.get("w")) for col in table.findall("a:tblGrid/a:gridCol", NS)))
                self.assertEqual(int(extent.get("cy")), sum(int(row.get("h")) for row in table.findall("a:tr", NS)))
                self.assertLessEqual(int(offset.get("y")) + int(extent.get("cy")), 5143500)

    def test_review_cannot_bypass_an_unrelated_source_error(self):
        bad = analysis_fixture(review=True)
        bad["blockers"].append({"message": "Unknown zone", "source": {"row_number": 35}})
        with self.assertRaises(PortableReportError): self.render(bad)

    def test_partial_quarter_is_visible_on_every_slide_and_preserves_review_flags(self):
        for review in (False, True):
            analysis = analysis_fixture(review=review)
            analysis["period"] = {"year": 2026, "quarter": 4}
            analysis["incomplete_current_quarter"] = True
            output = self.root / ("partial-review.pptx" if review else "partial.pptx")
            result = render_report(analysis, self.template, output, reporting_date="2026-12-05")
            self.assertTrue(result["partial"])
            self.assertEqual(result["status"], "needs_count_review" if review else "partial")
            with zipfile.ZipFile(output) as archive:
                for index in range(1, result["slide_count"] + 1):
                    slide = ET.fromstring(archive.read(f"ppt/slides/slide{index}.xml"))
                    text = " ".join(t.text or "" for t in slide.findall(".//a:t", NS))
                    self.assertIn("Partial quarter as of 2026-12-05", text)
                    notes = archive.read(f"ppt/notesSlides/notesSlide{index}.xml").decode()
                    self.assertIn("not full-quarter totals", notes)
                    if review and index in (1, 4):
                        self.assertIn("Pending", text)
                        self.assertIn("Data issue", archive.read(f"ppt/slides/slide{index}.xml").decode())

    def test_completed_quarter_does_not_receive_partial_label(self):
        result = self.render()
        self.assertFalse(result["partial"])
        self.assertEqual(result["status"], "ready")
        with zipfile.ZipFile(self.output) as archive:
            for name in archive.namelist():
                if name.startswith(("ppt/slides/slide", "ppt/notesSlides/notesSlide")) and name.endswith(".xml"):
                    self.assertNotIn(b"Partial quarter as of", archive.read(name))

    def test_cloud_utc_clock_uses_the_reporting_calendar_for_the_footer(self):
        class ReportingClock:
            @staticmethod
            def now(tz=None):
                instant = datetime(2026, 12, 6, 1, 0, tzinfo=timezone.utc)
                return instant.astimezone(tz)
        with patch("portable_pptx.datetime", ReportingClock):
            result = render_report(analysis_fixture(), self.template, self.output)
        self.assertEqual(result["reporting_date"], "2026-12-05")

    def test_overwrite_template_and_existing_output_are_refused(self):
        with self.assertRaises(PortableReportError): render_report(analysis_fixture(), self.template, self.template)
        self.output.write_bytes(b"user-owned-output")
        with self.assertRaises(PortableReportError): self.render()
        self.assertEqual(self.output.read_bytes(), b"user-owned-output")

    def test_invalid_xml_control_characters_are_rejected_without_truncation(self):
        bad = analysis_fixture(); bad["center_rows"][0]["center"] = "Center\x00Name"
        with self.assertRaises(PortableReportError): self.render(bad)

    def test_entity_template_is_rejected(self):
        malicious = self.root / "unsafe.pptx"
        with zipfile.ZipFile(self.template) as original, zipfile.ZipFile(malicious, "w") as altered:
            for item in original.infolist(): altered.writestr(item, b'<!DOCTYPE foo [<!ENTITY x "unsafe">]><x>&x;</x>' if item.filename == "ppt/theme/theme1.xml" else original.read(item.filename))
        with self.assertRaises(PortableReportError): render_report(analysis_fixture(), malicious, self.output)

    def test_noninteger_counts_and_period_are_rejected(self):
        for value in (True, 1.5, -1, "3"):
            bad = analysis_fixture(); bad["center_rows"][0]["participants"] = value
            with self.assertRaises(PortableReportError): self.render(bad)
        bad = analysis_fixture(); bad["period"]["quarter"] = 1.0
        with self.assertRaises(PortableReportError): self.render(bad)


if __name__ == "__main__":
    unittest.main()
