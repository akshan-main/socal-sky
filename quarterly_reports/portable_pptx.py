"""Populate the approved native PowerPoint report with only Python's standard library.

The four-page approved report is the template, not a new slide design. Theme,
masters, artwork, layouts and native table formatting stay in the package. Center
pages are cloned when needed. Counts that have not been confirmed remain pending.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone
import calendar
import hashlib
import io
import os
from pathlib import Path
import posixpath
import re
import unicodedata
import zipfile
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


P = "http://schemas.openxmlformats.org/presentationml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL = "http://schemas.openxmlformats.org/package/2006/relationships"
CT = "http://schemas.openxmlformats.org/package/2006/content-types"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
NS = {"p": P, "a": A, "r": R, "rel": REL, "ct": CT}
ZONES = ("East zone", "West zone", "Canada")
ACTIVITIES = ("Foundation", "Initiations", "Introspection 1", "Introspection 2", "Introspection 3")
ALIASES = {**{name: name for name in ACTIVITIES}, "I1": "Introspection 1", "I2": "Introspection 2", "I3": "Introspection 3"}
EMU = 9525
MAX_BYTES = 64 * 1024**2
MAX_EXPANDED = 128 * 1024**2
MAX_COUNT = 2**53 - 1
MAX_SLIDES = 500
for _prefix, _uri in (("p", P), ("a", A), ("r", R), ("mc", MC)):
    ET.register_namespace(_prefix, _uri)


class PortableReportError(ValueError):
    """Input or template cannot produce a complete, trustworthy report."""


def _text(value):
    value = str(value)
    if any(not (ch in "\t\n\r" or 0x20 <= ord(ch) <= 0xD7FF or 0xE000 <= ord(ch) <= 0xFFFD or 0x10000 <= ord(ch) <= 0x10FFFF) for ch in value):
        raise PortableReportError("A source label contains an unsupported XML control character.")
    return value


def _xml(data):
    upper = data.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise PortableReportError("XML entities and document types are not supported.")
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise PortableReportError("An Office XML part is invalid.") from exc


def _dump(root, source=b""):
    namespaces = dict((prefix or "", uri) for _, (prefix, uri) in ET.iterparse(io.BytesIO(source), events=("start-ns",))) if source else {}
    for prefix, uri in namespaces.items():
        if not re.fullmatch(r"ns\d+", prefix):
            ET.register_namespace(prefix, uri)
    # Namespace names in markup-compatibility attributes are values rather than
    # XML tags. ElementTree otherwise drops their declarations during serialization.
    serialized = ET.tostring(root, encoding="utf-8")
    required = set()
    for element in root.iter():
        for key, value in element.attrib.items():
            if key in (f"{{{MC}}}Ignorable", f"{{{MC}}}ProcessContent", "Requires"):
                required.update(token.split(":", 1)[0] for token in value.split())
    for prefix in required:
        if prefix in namespaces and f"xmlns:{prefix}=".encode() not in serialized:
            root.set(f"xmlns:{prefix}", namespaces[prefix])
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _read_package(path):
    path = Path(path)
    if path.stat().st_size > MAX_BYTES:
        raise PortableReportError("Template exceeds the 64 MB limit.")
    parts, total = {}, 0
    with zipfile.ZipFile(path) as archive:
        if len(archive.infolist()) > 5000:
            raise PortableReportError("Template contains too many parts.")
        for info in archive.infolist():
            name = info.filename
            if name in parts or name.startswith(("/", "\\")) or "\\" in name or ".." in name.split("/") or info.flag_bits & 1:
                raise PortableReportError("Template contains an unsafe or duplicate ZIP part.")
            total += info.file_size
            if info.file_size > 32 * 1024**2 or total > MAX_EXPANDED:
                raise PortableReportError("Expanded template exceeds its size limit.")
            if "vbaproject" in name.lower() or "/activex/" in name.lower():
                raise PortableReportError("Active content is not supported in report templates.")
            payload = archive.read(name)
            if name.endswith((".xml", ".rels")):
                _xml(payload)
            parts[name] = payload
    for name in ("[Content_Types].xml", "ppt/presentation.xml", "ppt/_rels/presentation.xml.rels"):
        if name not in parts:
            raise PortableReportError(f"Template is missing {name}.")
    return parts


def _part_target(owner, target):
    if "\\" in target or ":" in target:
        raise PortableReportError("An internal Office relationship has an invalid target.")
    result = posixpath.normpath(target.lstrip("/")) if target.startswith("/") else posixpath.normpath(posixpath.join(posixpath.dirname(owner), target))
    if result.startswith("../") or result == "..":
        raise PortableReportError("An Office relationship escapes the package.")
    return result


def _rels_path(part):
    parent, basename = posixpath.split(part)
    return posixpath.join(parent, "_rels", basename + ".rels")


def _strings(element):
    return "\n".join("".join(node.itertext()) for node in element.findall(".//a:t", NS))


def _set_text(container, value):
    """Replace text only, preserving the template paragraph/run formatting."""
    value = _text(value)
    body = container.find("a:txBody", NS) if container.tag == f"{{{A}}}tc" else container.find("p:txBody", NS)
    if body is None:
        raise PortableReportError("A required native text body is missing from the template.")
    template = body.find("a:p", NS)
    ppr = deepcopy(template.find("a:pPr", NS)) if template is not None and template.find("a:pPr", NS) is not None else None
    rpr = deepcopy(body.find(".//a:rPr", NS))
    for item in list(body):
        if item.tag == f"{{{A}}}p":
            body.remove(item)
    for line in value.split("\n"):
        paragraph = ET.SubElement(body, f"{{{A}}}p")
        if ppr is not None:
            paragraph.append(deepcopy(ppr))
        run = ET.SubElement(paragraph, f"{{{A}}}r")
        if rpr is not None:
            style = deepcopy(rpr)
            for link in list(style):
                if link.tag in (f"{{{A}}}hlinkClick", f"{{{A}}}hlinkMouseOver"):
                    style.remove(link)
            run.append(style)
        node = ET.SubElement(run, f"{{{A}}}t")
        node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        node.text = line


def _shape(root, *, name=None, containing=None):
    for item in root.findall("p:cSld/p:spTree/p:sp", NS):
        identity = item.find("p:nvSpPr/p:cNvPr", NS)
        if name and identity is not None and identity.get("name") == name:
            return item
        if containing and containing.casefold() in _strings(item).casefold():
            return item
    raise PortableReportError(f"Required template text was not found: {name or containing}")


def _table(root):
    frames = root.findall("p:cSld/p:spTree/p:graphicFrame", NS)
    matches = [(frame, frame.find(".//a:tbl", NS)) for frame in frames if frame.find(".//a:tbl", NS) is not None]
    if len(matches) != 1:
        raise PortableReportError("Each approved template slide must contain one native table.")
    frame, table = matches[0]
    if len(table.findall("a:tblGrid/a:gridCol", NS)) != 7:
        raise PortableReportError("Approved report tables must have seven columns.")
    return frame, table


def _cells(row):
    cells = row.findall("a:tc", NS)
    if len(cells) != 7:
        raise PortableReportError("A native table row does not contain seven cells.")
    return cells


def _table_geometry(frame, table):
    extent = frame.find("p:xfrm/a:ext", NS)
    if extent is None:
        raise PortableReportError("A table frame has no editable geometry.")
    extent.set("cx", str(sum(int(c.get("w", "0")) for c in table.findall("a:tblGrid/a:gridCol", NS))))
    extent.set("cy", str(sum(int(r.get("h", "0")) for r in table.findall("a:tr", NS))))


def _count(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > MAX_COUNT:
        raise PortableReportError("Attendance values must be nonnegative whole numbers within the supported range.")
    return value


def _add(a, b):
    return _count(a + _count(b))


def _normalize(analysis):
    if not isinstance(analysis, dict) or analysis.get("synthetic"):
        raise PortableReportError("A real engine analysis object is required.")
    review = analysis.get("review") is True
    issues = analysis.get("review_items") or []
    if not isinstance(issues, list) or any(not isinstance(item, dict) for item in issues):
        raise PortableReportError("Review items must be a list of explicit source-count records.")
    if analysis.get("conservation", {}).get("passed") is not True:
        raise PortableReportError("Source, center and zone conservation checks must pass.")
    if not review and (analysis.get("status") != "ready" or issues or analysis.get("blockers")):
        raise PortableReportError("Unresolved counts or other source errors can only appear in an explicit review draft.")
    if review and not issues:
        raise PortableReportError("A review draft must identify every unresolved participant count.")
    centers = {zone: {} for zone in ZONES}
    zone_values = {zone: [0] * 5 for zone in ZONES}

    def coordinate(row):
        zone, activity = row.get("zone"), ALIASES.get(row.get("activity"))
        if zone not in centers or activity is None:
            raise PortableReportError("An activity or zone is not mapped to the approved report.")
        return zone, ACTIVITIES.index(activity)

    def center_for(zone, name):
        if not isinstance(name, str) or not name.strip():
            raise PortableReportError("Every center needs its complete source identifier.")
        _text(name)
        if name not in centers[zone]:
            centers[zone][name] = {"name": name, "values": [0] * 5, "pending": {}, "sources": []}
        return centers[zone][name]

    prefix = "provisional_" if review and "provisional_center_rows" in analysis else ""
    rows = analysis.get(prefix + "center_rows")
    zone_rows = analysis.get("provisional_zone_totals" if review and "provisional_zone_totals" in analysis else "zone_totals")
    totals = analysis.get("provisional_totals" if review and "provisional_totals" in analysis else "totals")
    if not isinstance(rows, list) or not isinstance(zone_rows, list) or not isinstance(totals, dict):
        raise PortableReportError("Validated center rows, zone totals and source totals are required.")
    for row in rows:
        zone, index = coordinate(row)
        center = center_for(zone, row.get("center"))
        center["values"][index] = _add(center["values"][index], row.get("participants"))
        center["sources"].extend(row.get("source_rows") or [])
    for row in zone_rows:
        zone, index = coordinate(row)
        zone_values[zone][index] = _add(zone_values[zone][index], row.get("participants"))
    for zone in ZONES:
        for index in range(5):
            if sum(c["values"][index] for c in centers[zone].values()) != zone_values[zone][index]:
                raise PortableReportError(f"Center attendance does not reconcile with {zone} / {ACTIVITIES[index]}.")
    known = sum(sum(v) for v in zone_values.values())
    if _count(known) != _count(totals.get("participants")):
        raise PortableReportError("Center and zone attendance do not reconcile with the source total.")
    pending = {zone: set() for zone in ZONES}
    for item in issues:
        if isinstance(item.get("source_row"), bool) or not isinstance(item.get("source_row"), int) or item["source_row"] < 1:
            raise PortableReportError("Every unresolved count must identify its positive source row number.")
        zone, index = coordinate(item)
        center = center_for(zone, item.get("center"))
        center["pending"].setdefault(index, []).append(item)
        pending[zone].add(index)
        _text(item.get("raw_count", ""))
    for blocker in analysis.get("blockers") or []:
        source_row = (blocker.get("source") or {}).get("row_number", blocker.get("source_row"))
        message = str(blocker.get("message", "")).casefold()
        if not review or not any(item.get("source_row") == source_row for item in issues) or not ("participant" in message or "count" in message):
            raise PortableReportError("A source error outside the explicitly reviewed participant counts remains unresolved.")
    period = analysis.get("period") or {}
    year, quarter = period.get("year"), period.get("quarter")
    if isinstance(year, bool) or not isinstance(year, int) or not 1 <= year <= 9999 or isinstance(quarter, bool) or not isinstance(quarter, int) or quarter not in (1, 2, 3, 4):
        raise PortableReportError("A valid calendar reporting year and quarter are required.")
    return {"review": review, "partial": analysis.get("incomplete_current_quarter") is True, "issues": issues, "centers": centers, "values": zone_values, "pending": pending, "known": known, "year": year, "quarter": quarter}


def _report_date(value, analysis):
    value = value if value is not None else analysis.get("report_date")
    if value is None:
        try:
            return datetime.now(ZoneInfo("America/Los_Angeles")).date()
        except ZoneInfoNotFoundError:
            return datetime.now().astimezone().date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise PortableReportError("Reporting date must be a date or an ISO YYYY-MM-DD string.") from exc


def _period_text(model):
    year, quarter = model["year"], model["quarter"]
    first, last = (quarter - 1) * 3 + 1, quarter * 3
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    return f"Q{quarter} {year} reporting period\n01-{months[first-1]}-{year} to {calendar.monthrange(year,last)[1]:02d}-{months[last-1]}-{year}"


def _glyph_advance(character):
    """Conservative Arial-compatible advance in em, without loading a font.

    The approved body table uses Arial. Standard Latin sans-serif advances with
    a 12% allowance keep complete words together without treating a narrow 'i'
    like a wide 'W'. Unknown and wide glyphs retain a full-em safety allowance.
    """
    if unicodedata.combining(character):
        return 0.0
    if unicodedata.east_asian_width(character) in ("W", "F"):
        return 1.2
    uppercase = dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", (667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611)))
    lowercase = dict(zip("abcdefghijklmnopqrstuvwxyz", (556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556, 556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500)))
    punctuation = {" ": 278, "-": 333, ".": 278, ",": 278, ":": 278, ";": 278, "'": 222, '"': 355, "/": 278, "\\": 278, "(": 333, ")": 333, "[": 278, "]": 278, "+": 584, "=": 584, "_": 556, "&": 667, "@": 1015, "%": 889}
    base = unicodedata.normalize("NFD", character)[0]
    width = uppercase.get(base, lowercase.get(base, punctuation.get(base, 556 if base.isascii() and base.isdigit() else 1000)))
    return width / 1000 * 1.12


def _wrap_name(name, width_emu, row_template):
    """Wrap complete words first; split only a word wider than its entire cell."""
    cell = _cells(row_template)[0]
    rpr = cell.find(".//a:rPr", NS)
    points = int(rpr.get("sz", "1000")) / 100 if rpr is not None else 10
    properties = cell.find("a:tcPr", NS)
    available = width_emu - int(properties.get("marL", "76200")) - int(properties.get("marR", "76200")) if properties is not None else width_emu - 152400
    limit = available / (points * 12700)
    lines = []
    for paragraph in _text(name).replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        current, units = "", 0.0
        for word in paragraph.split():
            word_units = sum(_glyph_advance(character) for character in word)
            space_units = _glyph_advance(" ") if current else 0
            if current and units + space_units + word_units > limit:
                lines.append(current); current, units = "", 0.0
            if word_units <= limit:
                if current:
                    current += " "; units += _glyph_advance(" ")
                current += word; units += word_units
            else:
                # Preserve even an unusually long unbroken source identifier.
                for character in word:
                    advance = _glyph_advance(character)
                    if current and units + advance > limit:
                        lines.append(current); current, units = "", 0.0
                    current += character; units += advance
        lines.append(current)
    line_px = max(16.0, points * 96 / 72 * 1.25)
    return "\n".join(lines), int(max(46, len(lines) * line_px + 14) * EMU)


def _paginate(centers, table):
    rows = table.findall("a:tr", NS)
    if len(rows) < 3:
        raise PortableReportError("A center template requires header, center and total rows.")
    width = int(table.find("a:tblGrid/a:gridCol", NS).get("w"))
    header_height = int(rows[0].get("h", str(46 * EMU)))
    total_height = int(rows[-1].get("h", str(44 * EMU)))
    budget = 360 * EMU - header_height - total_height
    pages, page, used = [], [], 0
    for center in centers:
        wrapped, height = _wrap_name(center["name"], width, rows[1])
        if height > budget:
            raise PortableReportError(f"The complete center identifier cannot fit one template page: {center['name']!r}. Provide a shorter exact identifier rather than truncating it.")
        item = {**center, "wrapped": wrapped, "height": height}
        if page and used + height > budget:
            pages.append(page); page, used = [], 0
        page.append(item); used += height
    if page or not pages:
        pages.append(page)
    return pages


def _set_color(shape, color, *, bold=False):
    for run in shape.findall(".//a:rPr", NS):
        run.set("b", "1" if bold else "0")
        for child in list(run):
            if child.tag in (f"{{{A}}}solidFill", f"{{{A}}}gradFill"):
                run.remove(child)
        fill = ET.Element(f"{{{A}}}solidFill")
        ET.SubElement(fill, f"{{{A}}}srgbClr", {"val": color})
        # DrawingML character properties require fill before effects/fonts.
        # Appending after latin/ea/cs renders in some readers but is invalid.
        run.insert(1 if len(run) and run[0].tag == f"{{{A}}}ln" else 0, fill)


def _review_bracket(root, footer, text):
    shape = deepcopy(footer)
    identity = shape.find("p:nvSpPr/p:cNvPr", NS)
    identifiers = [int(e.get("id", "0")) for e in root.findall(".//p:cNvPr", NS)]
    identity.set("id", str(max(identifiers + [0]) + 1)); identity.set("name", "Data issue")
    _set_text(shape, text); _set_color(shape, "C00000")
    transform = shape.find("p:spPr/a:xfrm", NS)
    if transform is None:
        raise PortableReportError("Template footer has no editable text geometry.")
    transform.find("a:off", NS).attrib.update({"x": str(10 * EMU), "y": str(454 * EMU)})
    transform.find("a:ext", NS).attrib.update({"cx": str(855 * EMU), "cy": str(22 * EMU)})
    root.find("p:cSld/p:spTree", NS).append(shape)


def _remove_review_shapes(root):
    tree = root.find("p:cSld/p:spTree", NS)
    for shape in tree.findall("p:sp", NS):
        identity = shape.find("p:nvSpPr/p:cNvPr", NS)
        if identity is not None and identity.get("name") == "Data issue":
            tree.remove(shape)


def _set_notes(root, cues, sources):
    body_shape = None
    for shape in root.findall("p:cSld/p:spTree/p:sp", NS):
        placeholder = shape.find("p:nvSpPr/p:nvPr/p:ph", NS)
        if placeholder is not None and placeholder.get("type") == "body":
            body_shape = shape; break
    if body_shape is None:
        raise PortableReportError("The approved template has no native notes body.")
    _set_text(body_shape, "")
    body = body_shape.find("p:txBody", NS)
    for child in list(body):
        if child.tag == f"{{{A}}}p": body.remove(child)
    for heading, entries in (("Notes", cues), ("Sources", sources)):
        if heading == "Sources":
            ET.SubElement(body, f"{{{A}}}p"); ET.SubElement(body, f"{{{A}}}p")
        paragraph = ET.SubElement(body, f"{{{A}}}p")
        run = ET.SubElement(paragraph, f"{{{A}}}r"); ET.SubElement(run, f"{{{A}}}rPr", {"b": "1"})
        ET.SubElement(run, f"{{{A}}}t").text = heading
        for entry in entries:
            paragraph = ET.SubElement(body, f"{{{A}}}p")
            properties = ET.SubElement(paragraph, f"{{{A}}}pPr", {"marL": "228600", "indent": "-171450"})
            ET.SubElement(properties, f"{{{A}}}buChar", {"char": "•"})
            run = ET.SubElement(paragraph, f"{{{A}}}r")
            ET.SubElement(run, f"{{{A}}}t").text = _text(entry)


def _base_notes(analysis, model, stamp):
    sources = [
        f"Source workbook: {analysis.get('source_url') or (analysis.get('source') or {}).get('path') or 'Submitted center-activity source'}",
        f"Source SHA256: {(analysis.get('source') or {}).get('sha256') or 'See accompanying analysis'}",
        f"Analysis: {analysis.get('analysis_path') or 'Accompanying audit JSON'}",
        f"Q{model['quarter']} {model['year']}: selected submitted event attendance only.",
        "Attendance instances are not unique people. Zero means no matching submitted count, not verified absence of activity.",
        "Combined initiation counts enter the Initiations category once. Source program wording remains in the audit.",
    ]
    if model["partial"]:
        sources.append(f"Partial quarter as of {stamp}: Q{model['quarter']} {model['year']} is still in progress. These submitted attendance instances are not full-quarter totals.")
    for item in model["issues"]:
        sources.append(f"UNRESOLVED COUNT: row {item.get('source_row', '?')}; {item.get('zone')}; {item.get('center')}; {item.get('activity')}; submitted count: {item.get('raw_count')}. No unresolved value enters a displayed total.")
    sources.extend(str(warning) for warning in analysis.get("warnings") or [])
    return sources


def _fill_summary(root, model, stamp):
    _remove_review_shapes(root)
    frame, table = _table(root)
    rows = table.findall("a:tr", NS)
    if len(rows) != 8:
        raise PortableReportError("The approved summary must contain two header rows, five activities and one total row.")
    for index, label in enumerate(("Foundation course", "Initiations", "Introspection – 1", "Introspection – 2", "Introspection – 3")):
        cells = _cells(rows[index + 2]); _set_text(cells[0], str(index + 1)); _set_text(cells[1], label)
        for column, zone in enumerate(ZONES):
            _set_text(cells[column + 2], "Pending" if index in model["pending"][zone] else str(model["values"][zone][index]))
        unresolved = any(index in model["pending"][zone] for zone in ZONES)
        _set_text(cells[5], "Pending" if unresolved else str(sum(model["values"][zone][index] for zone in ZONES)))
        _set_text(cells[6], "Count needs review" if unresolved else "Combined initiation attendance" if index == 1 else "")
    cells = _cells(rows[-1]); _set_text(cells[0], ""); _set_text(cells[1], "Total attendance")
    for column, zone in enumerate(ZONES):
        _set_text(cells[column + 2], "Pending" if model["pending"][zone] else str(sum(model["values"][zone])))
    _set_text(cells[5], "Pending" if model["review"] else str(model["known"])); _set_text(cells[6], "Needs count review" if model["review"] else "Submitted activities")
    _set_text(_shape(root, containing="reporting period"), _period_text(model))
    footer = _shape(root, containing="Updated")
    timestamp = f"Partial quarter as of {stamp}" if model["partial"] else f"Updated {stamp}"
    _set_text(footer, f"Submitted activities only. Attendance instances, not unique people.\n{timestamp}")
    if model["review"]:
        _review_bracket(root, footer, f"[Confirm {len(model['issues'])} submitted participant count(s). Affected activity and overall totals remain pending.]")
    _table_geometry(frame, table)


def _fill_center(root, zone, page, page_index, page_count, model, stamp):
    _remove_review_shapes(root)
    frame, table = _table(root); old_rows = table.findall("a:tr", NS)
    heading, body_template, total_template = deepcopy(old_rows[0]), old_rows[1], old_rows[-1]
    for old in old_rows: table.remove(old)
    table.append(heading)
    for center_index, center in enumerate(page):
        row = deepcopy(body_template); row.set("h", str(center["height"]))
        values = [center["wrapped"], *["Pending" if i in center["pending"] else str(value) for i, value in enumerate(center["values"])], "Pending" if center["pending"] else str(sum(center["values"]))]
        for cell, value in zip(_cells(row), values):
            _set_text(cell, value)
            properties = cell.find("a:tcPr", NS)
            fill = properties.find("a:solidFill", NS)
            if fill is None: fill = ET.SubElement(properties, f"{{{A}}}solidFill")
            for child in list(fill): fill.remove(child)
            ET.SubElement(fill, f"{{{A}}}srgbClr", {"val": "CDD4EA" if center_index % 2 == 0 else "E8ECF5"})
        table.append(row)
    if not page:
        row = deepcopy(body_template)
        for cell, value in zip(_cells(row), ["No submitted rows", "—", "—", "—", "—", "—", "—"]): _set_text(cell, value)
        table.append(row)
    total = deepcopy(total_template)
    page_pending = {i for center in page for i in center["pending"]}
    page_values = [sum(center["values"][i] for center in page) for i in range(5)]
    total_values = ["Page attendance" if page_count > 1 else "Zone attendance", *["Pending" if i in page_pending else str(value) for i, value in enumerate(page_values)], "Pending" if page_pending else str(sum(page_values))]
    for cell, value in zip(_cells(total), total_values): _set_text(cell, value)
    table.append(total); _table_geometry(frame, table)
    suffix = f" ({page_index}/{page_count})" if page_count > 1 else ""
    _set_text(_shape(root, name="zone-title"), f"{zone} – Center attendance{suffix}")
    _set_text(_shape(root, name="reporting-period"), _period_text(model))
    footer = _shape(root, name="zone-footer")
    zone_total = "Pending" if model["pending"][zone] else str(sum(model["values"][zone]))
    timestamp = f"Partial quarter as of {stamp}" if model["partial"] else f"Updated {stamp}"
    _set_text(footer, f"Submitted attendance instances. I1–I3: Introspection 1–3.\nZone total (all pages): {zone_total}. Page {page_index} of {page_count}. {timestamp}\n0 means no matching submitted count.")
    if any(item["zone"] == zone for item in model["issues"]):
        _review_bracket(root, footer, "[Confirm the submitted participant count. Affected center, activity and zone totals remain pending.]")
    return {"zone": zone, "page": page_index, "pages": page_count, "centers": [center["name"] for center in page], "known_attendance": sum(page_values), "pending": bool(page_pending), "zone_total": None if model["pending"][zone] else sum(model["values"][zone])}


def render_report(analysis, template_path, output_path, reporting_date=None):
    """Populate an approved report template; return metadata after complete export.

    The output must be a new .pptx path. ``analysis`` is the reconciled engine
    audit; unresolved participant counts require ``review=True`` and explicit
    ``review_items`` including center, zone, activity, raw_count and source_row.
    The source template is never overwritten. No Codex installation is required.
    """
    model = _normalize(analysis); stamp = _report_date(reporting_date, analysis).isoformat()
    template, output = Path(template_path), Path(output_path)
    if output.suffix.lower() != ".pptx" or output.resolve() == template.resolve():
        raise PortableReportError("Output must be a new .pptx file, separate from the template.")
    if output.exists() or output.is_symlink():
        raise PortableReportError("Output already exists; choose a new report filename.")
    parts = _read_package(template)
    presentation = _xml(parts["ppt/presentation.xml"]); rels = _xml(parts["ppt/_rels/presentation.xml.rels"])
    ids = presentation.find("p:sldIdLst", NS)
    relation_map = {item.get("Id"): item for item in rels}
    slide_parts = []
    for item in list(ids) if ids is not None else []:
        relation = relation_map.get(item.get(f"{{{R}}}id"))
        if relation is None: raise PortableReportError("A template slide relationship is missing.")
        slide_parts.append(_part_target("ppt/presentation.xml", relation.get("Target", "")))
    if len(slide_parts) != 4:
        raise PortableReportError("Use the approved four-page summary/East/West/Canada template.")
    dimensions = presentation.find("p:sldSz", NS)
    if dimensions is None or (dimensions.get("cx"), dimensions.get("cy")) != ("9144000", "5143500"):
        raise PortableReportError("The approved template must retain its 960 × 540 pixel slide dimensions.")
    roots = [_xml(parts[name]) for name in slide_parts]
    for index, zone in enumerate(ZONES, 1):
        if not _strings(_shape(roots[index], name="zone-title")).startswith(zone):
            raise PortableReportError("Template center pages must be in East, West, Canada order.")
    _fill_summary(roots[0], model, stamp)
    descriptors = [(slide_parts[0], roots[0], None)]
    next_slide = max(int(re.search(r"slide(\d+)\.xml$", name).group(1)) for name in parts if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)) + 1
    page_metadata = []
    for index, zone in enumerate(ZONES, 1):
        _, table = _table(roots[index])
        centers = sorted(model["centers"][zone].values(), key=lambda center: (center["name"].casefold(), center["name"]))
        pages = _paginate(centers, table)
        for number, page in enumerate(pages, 1):
            root = deepcopy(roots[index])
            metadata = _fill_center(root, zone, page, number, len(pages), model, stamp)
            page_metadata.append(metadata)
            name = slide_parts[index] if number == 1 else f"ppt/slides/slide{next_slide}.xml"
            if number > 1: next_slide += 1
            descriptors.append((name, root, index))
    if len(descriptors) > MAX_SLIDES:
        raise PortableReportError("Report exceeds the 500-slide safety limit.")
    source_notes = _base_notes(analysis, model, stamp)
    content_types = _xml(parts["[Content_Types].xml"])
    existing_overrides = {entry.get("PartName") for entry in content_types}
    next_notes = max([int(re.search(r"notesSlide(\d+)\.xml$", name).group(1)) for name in parts if re.fullmatch(r"ppt/notesSlides/notesSlide\d+\.xml", name)] + [0]) + 1
    page_cursor = 0
    slide_relationships = [item for item in rels if item.get("Type", "").endswith("/slide")]
    for relation in slide_relationships: rels.remove(relation)
    for child in list(ids): ids.remove(child)
    for output_index, (name, root, original_index) in enumerate(descriptors, 1):
        source_index = 0 if original_index is None else original_index
        source_part = slide_parts[source_index]
        relation_path = _rels_path(source_part)
        if relation_path not in parts: raise PortableReportError("A template slide relationship part is missing.")
        slide_rels = _xml(parts[relation_path])
        notes_relation = next((rel for rel in slide_rels if rel.get("Type", "").endswith("/notesSlide")), None)
        if notes_relation is None: raise PortableReportError("The approved template requires native notes on every slide.")
        source_note = _part_target(source_part, notes_relation.get("Target", ""))
        if source_note not in parts: raise PortableReportError("A template notes part is missing.")
        note_name = source_note if name == source_part else f"ppt/notesSlides/notesSlide{next_notes}.xml"
        if name != source_part: next_notes += 1
        notes = _xml(parts[source_note]); notes_rel_path = _rels_path(source_note)
        if notes_rel_path not in parts: raise PortableReportError("A notes-to-slide relationship is missing.")
        note_rels = _xml(parts[notes_rel_path])
        back_reference = next((rel for rel in note_rels if rel.get("Type", "").endswith("/slide")), None)
        if back_reference is None: raise PortableReportError("A notes part has no slide back-reference.")
        back_reference.set("Target", "/" + name); notes_relation.set("Target", "/" + note_name)
        cues = ["Figures count attendance instances, not unique participants."]
        if output_index > 1:
            metadata = page_metadata[page_cursor]; page_cursor += 1
            cues += [f"{metadata['zone']}: page {metadata['page']} of {metadata['pages']}. The table subtotal includes only displayed centers; the footer states the complete zone total."]
            cues += [f"Complete source center identifier: {center}" for center in metadata["centers"]]
        if model["review"]: cues.append("This is a review draft. Confirm unresolved submitted participant counts before finalizing affected totals.")
        _set_notes(notes, cues, source_notes)
        parts[name] = _dump(root, parts[source_part]); parts[_rels_path(name)] = _dump(slide_rels, parts[relation_path])
        parts[note_name] = _dump(notes, parts[source_note]); parts[_rels_path(note_name)] = _dump(note_rels, parts[notes_rel_path])
        relation_id = f"rIdPortableReport{output_index}"
        if any(rel.get("Id") == relation_id for rel in rels): raise PortableReportError("Presentation relationship ID collision.")
        ET.SubElement(rels, f"{{{REL}}}Relationship", {"Id": relation_id, "Type": R + "/slide", "Target": "/" + name})
        ET.SubElement(ids, f"{{{P}}}sldId", {"id": str(255 + output_index), f"{{{R}}}id": relation_id})
        for part, kind in ((name, "slide"), (note_name, "notesSlide")):
            if "/" + part not in existing_overrides:
                ET.SubElement(content_types, f"{{{CT}}}Override", {"PartName": "/" + part, "ContentType": f"application/vnd.openxmlformats-officedocument.presentationml.{kind}+xml"})
                existing_overrides.add("/" + part)
    parts["ppt/presentation.xml"] = _dump(presentation, parts["ppt/presentation.xml"])
    parts["ppt/_rels/presentation.xml.rels"] = _dump(rels, parts["ppt/_rels/presentation.xml.rels"])
    parts["[Content_Types].xml"] = _dump(content_types, parts["[Content_Types].xml"])
    if "docProps/app.xml" in parts:
        app = _xml(parts["docProps/app.xml"])
        for field in ("Slides", "Notes"):
            node = app.find("{http://schemas.openxmlformats.org/officeDocument/2006/extended-properties}" + field)
            if node is not None: node.text = str(len(descriptors))
        parts["docProps/app.xml"] = _dump(app, parts["docProps/app.xml"])
    if "docProps/core.xml" in parts:
        core = _xml(parts["docProps/core.xml"])
        modified = core.find("{http://purl.org/dc/terms/}modified")
        if modified is not None: modified.text = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        parts["docProps/core.xml"] = _dump(core, parts["docProps/core.xml"])
    # Validate local targets before writing. Never copy an unchecked external-file
    # relationship into a report handed to another person.
    for name, payload in parts.items():
        if not name.endswith(".rels"): continue
        parent, basename = posixpath.split(name); owner = posixpath.join(posixpath.dirname(parent), basename[:-5]) if name != "_rels/.rels" else ""
        for relation in _xml(payload):
            if relation.get("TargetMode") == "External":
                if not relation.get("Type", "").endswith("/hyperlink") or not re.match(r"^(https?://|mailto:)", relation.get("Target", ""), re.I):
                    raise PortableReportError("An unsupported external-file relationship is present in the template.")
            elif _part_target(owner, relation.get("Target", "")) not in parts:
                raise PortableReportError("A report relationship points to a missing package part.")
    output.parent.mkdir(parents=True, exist_ok=True)
    created_identity = None
    try:
        # Exclusive creation also works on exFAT/T7 volumes without hard links.
        with output.open("xb") as handle:
            info = os.fstat(handle.fileno()); created_identity = (info.st_dev, info.st_ino)
            with zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                for name, payload in parts.items(): archive.writestr(name, payload)
            handle.flush(); os.fsync(handle.fileno())
    except Exception:
        if created_identity is not None:
            try:
                current = output.lstat()
                if (current.st_dev, current.st_ino) == created_identity: output.unlink()
            except FileNotFoundError:
                pass
        raise
    return {"path": str(output.resolve()), "status": "needs_count_review" if model["review"] else "partial" if model["partial"] else "ready", "review": model["review"], "partial": model["partial"], "slide_count": len(descriptors), "pages": page_metadata, "known_attendance": model["known"], "review_count": len(model["issues"]), "reporting_date": stamp, "source_sha256": (analysis.get("source") or {}).get("sha256"), "template_sha256": hashlib.sha256(template.read_bytes()).hexdigest(), "output_sha256": hashlib.sha256(output.read_bytes()).hexdigest(), "native_table_count": len(descriptors)}
