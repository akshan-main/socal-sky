"""Read-only, dependency-free source inspection and quarterly aggregation.

The source mapping is deliberate: headers and zone aliases are never inferred.
Only ISO dates are accepted without an explicit ``date_format``. A sessions
column is required unless ``row_grain: event`` explicitly establishes one event
per source row. Formula cells use their workbook-supplied cached values; this
module does not calculate Excel formulas.
"""

from __future__ import annotations

import csv
import hashlib
import io
import posixpath
import re
import zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.etree import ElementTree as ET

ZONES = ("East zone", "West zone", "Canada")
ACTIVITIES = (
    "Foundation", "Initiations", "Initiation - Anna", "Initiation - Shanthi",
    "Initiation - Thuriam", "Introspection 1", "Introspection 2",
    "Introspection 3",
)
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_ZIP_MEMBERS = 5000
MAX_MEMBER_BYTES = 32 * 1024 * 1024
MAX_EXPANDED_BYTES = 128 * 1024 * 1024
MAX_ROWS = 100000
MAX_COLUMNS = 512
MAX_COUNT = 9223372036854775807
MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
NS = {"m": MAIN_NS, "r": REL_NS}


class SourceError(ValueError):
    """The source cannot be interpreted safely or without guessing."""


def _key(value):
    return " ".join(str(value).strip().casefold().split())


def _present(value):
    return value is not None and str(value).strip() != ""


def _safe_xml(data):
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise SourceError("XML document types and entities are not supported.")
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise SourceError(f"Invalid workbook XML: {exc}") from exc


def _col_index(reference):
    match = re.fullmatch(r"([A-Z]+)[1-9][0-9]*", reference or "")
    if not match:
        raise SourceError(f"Invalid workbook cell reference: {reference!r}")
    number = 0
    for character in match.group(1):
        number = number * 26 + ord(character) - ord("A") + 1
    if number > MAX_COLUMNS:
        raise SourceError(f"Source exceeds the supported {MAX_COLUMNS} columns.")
    return number - 1


def _date_style_ids(styles):
    if styles is None:
        return set()
    builtin = set(range(14, 23)) | set(range(27, 37)) | set(range(45, 48)) | set(range(50, 59))
    custom = {}
    for item in styles.findall("m:numFmts/m:numFmt", NS):
        code = item.get("formatCode", "")
        # Remove literals/escaped characters before looking for date symbols.
        cleaned = re.sub(r'"[^\"]*"|\\.|\[[^\]]*\]', "", code).lower()
        custom[int(item.get("numFmtId", "0"))] = bool(re.search(r"[yd]", cleaned))
    return {
        index for index, item in enumerate(styles.findall("m:cellXfs/m:xf", NS))
        if int(item.get("numFmtId", "0")) in builtin
        or custom.get(int(item.get("numFmtId", "0")), False)
    }


def _excel_date(value, epoch_1904=False):
    try:
        serial = Decimal(str(value))
        if not serial.is_finite() or serial < 0 or serial > 2958465:
            raise ValueError
        # Excel's fictitious 1900-02-29 has no real-world date.
        if not epoch_1904 and 60 <= serial < 61:
            raise SourceError("Excel serial date 60 represents the nonexistent 1900-02-29.")
        base = datetime(1904, 1, 1) if epoch_1904 else datetime(1899, 12, 31)
        adjusted = serial if epoch_1904 or serial < 60 else serial - 1
        result = base + timedelta(days=float(adjusted))
        return result.date().isoformat() if result.time() == datetime.min.time() else result.isoformat()
    except (InvalidOperation, ValueError, OverflowError) as exc:
        raise SourceError(f"Invalid Excel serial date: {value!r}") from exc


def _xlsx_tables(data):
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SourceError("The XLSX file is not a valid ZIP workbook.") from exc
    with archive:
        members = archive.infolist()
        if len(members) > MAX_ZIP_MEMBERS:
            raise SourceError("Workbook contains too many ZIP members.")
        total = 0
        seen = set()
        for member in members:
            name = member.filename
            if name in seen:
                raise SourceError(f"Duplicate workbook ZIP member: {name}")
            seen.add(name)
            if name.startswith(("/", "\\")) or "\\" in name or ".." in name.split("/"):
                raise SourceError("Workbook contains an unsafe ZIP member path.")
            if member.flag_bits & 1:
                raise SourceError("Encrypted workbooks are not supported.")
            if member.file_size > MAX_MEMBER_BYTES:
                raise SourceError("Workbook ZIP member is too large.")
            total += member.file_size
            if total > MAX_EXPANDED_BYTES:
                raise SourceError("Expanded workbook exceeds the size limit.")
            if member.file_size > 1024 * 1024 and member.file_size > max(1, member.compress_size) * 500:
                raise SourceError("Workbook ZIP member has an excessive expansion ratio.")

        def read_xml(name, optional=False):
            if name not in seen:
                if optional:
                    return None
                raise SourceError(f"Workbook is missing {name}.")
            return _safe_xml(archive.read(name))

        workbook = read_xml("xl/workbook.xml")
        relations = read_xml("xl/_rels/workbook.xml.rels")
        targets = {}
        for rel in relations.findall(f"{{{PKG_REL_NS}}}Relationship"):
            if rel.get("TargetMode") == "External":
                continue
            target = rel.get("Target", "")
            resolved = posixpath.normpath(target.lstrip("/")) if target.startswith("/") else posixpath.normpath("xl/" + target)
            if not resolved.startswith("xl/") or "\\" in resolved:
                raise SourceError("Workbook relationship points outside its workbook folder.")
            targets[rel.get("Id")] = resolved
        shared_xml = read_xml("xl/sharedStrings.xml", optional=True)
        shared = [] if shared_xml is None else [
            "".join(item.itertext()) for item in shared_xml.findall("m:si", NS)
        ]
        styles = _date_style_ids(read_xml("xl/styles.xml", optional=True))
        properties = workbook.find("m:workbookPr", NS)
        epoch_1904 = properties is not None and properties.get("date1904") in ("1", "true")
        tables = []
        for sheet in workbook.findall("m:sheets/m:sheet", NS):
            relationship = sheet.get(f"{{{REL_NS}}}id")
            if relationship not in targets:
                raise SourceError(f"Worksheet relationship is unavailable for {sheet.get('name')!r}.")
            sheet_xml = read_xml(targets[relationship])
            rows = []
            formula_count = 0
            seen_rows = set()
            for row in sheet_xml.findall("m:sheetData/m:row", NS):
                if len(rows) >= MAX_ROWS:
                    raise SourceError(f"Worksheet exceeds the supported {MAX_ROWS} rows.")
                number = int(row.get("r", str(len(rows) + 1)))
                if number < 1 or number in seen_rows:
                    raise SourceError("Worksheet contains an invalid or duplicate row number.")
                seen_rows.add(number)
                cells = {}
                raw_cells = {}
                formulas = {}
                for cell in row.findall("m:c", NS):
                    reference = cell.get("r", "")
                    column = _col_index(reference)
                    if int(re.search(r"[0-9]+$", reference).group()) != number or column in cells:
                        raise SourceError("Worksheet cell references do not match their row or are duplicated.")
                    value_node = cell.find("m:v", NS)
                    raw = None if value_node is None else value_node.text
                    cell_type = cell.get("t", "n")
                    if cell_type == "s":
                        try:
                            value = shared[int(raw)]
                        except (TypeError, ValueError, IndexError) as exc:
                            raise SourceError(f"Invalid shared string reference in {reference}.") from exc
                    elif cell_type == "inlineStr":
                        inline = cell.find("m:is", NS)
                        value = "" if inline is None else "".join(inline.itertext())
                    else:
                        value = raw
                    raw_cells[column] = value
                    if cell_type not in ("s", "inlineStr", "str", "e", "b") and int(cell.get("s", "0")) in styles and raw not in (None, ""):
                        value = _excel_date(raw, epoch_1904)
                    cells[column] = value
                    formula = cell.find("m:f", NS)
                    if formula is not None:
                        formulas[reference] = formula.text or ""
                        formula_count += 1
                width = max(cells, default=-1) + 1
                rows.append({
                    "row_number": number,
                    "values": [cells.get(index) for index in range(width)],
                    "raw_values": [raw_cells.get(index) for index in range(width)],
                    "formulas": formulas,
                })
            tables.append({"name": sheet.get("name", ""), "rows": rows, "formula_cells": formula_count})
        if not tables:
            raise SourceError("Workbook has no worksheets.")
        return tables


def _load(path, mapping=None):
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise SourceError(f"Source file does not exist: {source}")
    size = source.stat().st_size
    if size > MAX_SOURCE_BYTES:
        raise SourceError("Source exceeds the 64 MiB file limit.")
    data = source.read_bytes()
    metadata = {"path": str(source), "name": source.name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    suffix = source.suffix.casefold()
    if suffix == ".xlsx":
        tables = _xlsx_tables(data)
        metadata["format"] = "xlsx"
    elif suffix in (".csv", ".tsv"):
        settings = mapping or {}
        encoding = settings.get("encoding", "utf-8-sig")
        try:
            text = data.decode(encoding)
        except (UnicodeError, LookupError) as exc:
            raise SourceError("Cannot decode source; set its encoding explicitly in mapping.json.") from exc
        delimiter = settings.get("delimiter", "\t" if suffix == ".tsv" else ",")
        if not isinstance(delimiter, str) or len(delimiter) != 1:
            raise SourceError("The CSV delimiter must be one character.")
        rows = []
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        try:
            while True:
                start_line = reader.line_num + 1
                try:
                    values = next(reader)
                except StopIteration:
                    break
                if len(rows) >= MAX_ROWS or len(values) > MAX_COLUMNS:
                    raise SourceError("Source exceeds the supported row or column limit.")
                rows.append({"row_number": len(rows) + 1, "values": values, "raw_values": list(values), "source_line_start": start_line, "source_line_end": reader.line_num, "formulas": {}})
        except csv.Error as exc:
            raise SourceError(f"Invalid CSV at physical line {reader.line_num}: {exc}") from exc
        tables = [{"name": source.name, "rows": rows, "formula_cells": 0}]
        metadata["format"] = suffix[1:]
    else:
        raise SourceError("Supported input formats are CSV, TSV, and XLSX. Export legacy XLS as XLSX first.")
    return metadata, tables


def inspect_file(path):
    """Return source metadata and sheet/header candidates without guessing a schema."""
    try:
        source, tables = _load(path)
        sheets = []
        for table in tables:
            nonempty = [row for row in table["rows"] if any(_present(value) for value in row["values"])]
            candidates = [{"row_number": row["row_number"], "values": row["values"]} for row in nonempty[:5]]
            sheets.append({"name": table["name"], "row_count": len(table["rows"]), "nonempty_rows": len(nonempty), "column_count": max((len(row["values"]) for row in table["rows"]), default=0), "header_candidates": candidates, "formula_cells": table["formula_cells"]})
        return {"status": "ready", "source": source, "sheets": sheets, "blockers": []}
    except (SourceError, OSError, ValueError, zipfile.BadZipFile) as exc:
        return {"status": "blocked", "blockers": [{"code": "source_error", "message": str(exc)}], "sheets": []}


def load_file(path, mapping=None):
    """Read an immutable source snapshot for reuse across quarter calculations.

    The returned metadata and tables belong to the caller. Pass the pair as
    ``loaded`` to aggregate_file; neither object is changed by aggregation.
    The caller remains responsible for detecting a changed source on disk.
    """
    return _load(path, mapping)


def quarter_bounds(year, quarter):
    """Return inclusive start and exclusive end of a calendar quarter."""
    if isinstance(year, bool) or not isinstance(year, int) or not 1 <= year <= 9998:
        raise SourceError("Reporting year must be an explicit integer from 1 to 9998.")
    if isinstance(quarter, bool) or quarter not in (1, 2, 3, 4):
        raise SourceError("Reporting quarter must be an explicit integer from 1 to 4.")
    start_month = (quarter - 1) * 3 + 1
    return date(year, start_month, 1), date(year + 1, 1, 1) if quarter == 4 else date(year, start_month + 3, 1)


def _parse_date(value, mapping):
    if value in (None, ""):
        raise SourceError("Missing date.")
    text = str(value).strip()
    if mapping.get("excel_serial_dates"):
        text = _excel_date(text, bool(mapping.get("excel_epoch_1904", False)))
    date_format = mapping.get("date_format")
    try:
        if date_format:
            return datetime.strptime(text, date_format).date()
        # Ambiguous localized dates require the owner's explicit format.
        if not re.match(r"^\d{4}-\d{2}-\d{2}(?:$|T| )", text):
            raise ValueError
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date() if len(text) > 10 else date.fromisoformat(text)
    except ValueError as exc:
        raise SourceError(f"Invalid or ambiguous date {text!r}; provide date_format when it is not ISO YYYY-MM-DD.") from exc


def _count(value, field):
    if value is None or str(value).strip() == "":
        raise SourceError(f"Missing {field}; blank is not zero.")
    try:
        amount = Decimal(str(value).strip())
        if not amount.is_finite() or amount < 0 or amount > MAX_COUNT or amount != amount.to_integral_value():
            raise InvalidOperation
        return int(amount)
    except (InvalidOperation, ValueError) as exc:
        raise SourceError(f"Invalid {field}: {value!r}; a nonnegative whole-number count within the supported 64-bit range is required.") from exc


def _alias_map(custom, canonical, field):
    aliases = {_key(value): value for value in canonical}
    if custom is None:
        return aliases
    if not isinstance(custom, dict):
        raise SourceError(f"{field} must be an object mapping source values to canonical names.")
    for raw, target in custom.items():
        if target is not None and target not in canonical:
            raise SourceError(f"Invalid canonical {field} value: {target!r}.")
        key = _key(raw)
        if key in aliases and aliases[key] != target:
            raise SourceError(f"Conflicting canonical {field} alias: {raw!r}.")
        aliases[key] = target
    return aliases


def _summary(rows, keys):
    totals = {}
    for row in rows:
        key = tuple(row[field] for field in keys)
        if key not in totals:
            totals[key] = {**dict(zip(keys, key)), "participants": 0, "sessions": 0, "source_rows": []}
        target = totals[key]
        target["participants"] += row["participants"]
        target["sessions"] += row["sessions"]
        target["source_rows"].append(row["source"])
    return sorted(totals.values(), key=lambda row: tuple(str(row[field]).casefold() for field in keys))


def _validated_count_overrides(mapping, source, table, participant_index, header_number):
    """Validate source-bound corrections without changing any original cells."""
    configured = mapping.get("count_overrides", [])
    if not isinstance(configured, list):
        raise SourceError("count_overrides must be a list of explicit source-bound corrections.")
    available_rows = {row["row_number"]: row for row in table["rows"]}
    validated = {}
    required = ("source_sha256", "sheet", "row_number", "original_participants", "participants", "reason")
    for override in configured:
        if not isinstance(override, dict) or any(field not in override for field in required):
            raise SourceError("Each count override requires source_sha256, sheet, row_number, original_participants, participants, and reason.")
        if override["source_sha256"] != source["sha256"]:
            raise SourceError("Count override source fingerprint does not match the current source file.")
        if override["sheet"] != table["name"]:
            raise SourceError("Count override sheet does not match the explicitly selected worksheet.")
        number = override["row_number"]
        if isinstance(number, bool) or not isinstance(number, int) or number <= header_number or number not in available_rows:
            raise SourceError("Count override row_number must identify an existing data row after the header.")
        if number in validated:
            raise SourceError(f"More than one count override targets source row {number}.")
        raw_values = available_rows[number]["raw_values"]
        original = raw_values[participant_index] if participant_index < len(raw_values) else None
        if override["original_participants"] != original:
            raise SourceError(f"Count override original_participants does not exactly match the original source value at row {number}.")
        if not isinstance(override["reason"], str) or not override["reason"].strip():
            raise SourceError(f"Count override at row {number} requires a nonblank explanation.")
        validated[number] = {
            "source_sha256": source["sha256"], "sheet": table["name"],
            "row_number": number, "field": "participants", "original_participants": original,
            "participants": _count(override["participants"], "override participants"),
            "reason": override["reason"].strip(),
        }
    return validated


def aggregate_file(path, mapping, year, quarter, *, loaded=None):
    """Validate explicitly mapped event records and aggregate one calendar quarter.

    ``mapping`` keys: ``columns`` (date/zone/center/activity/participants and
    sessions), ``sheet_name``, ``header_row`` (1 based), optional ``date_format``,
    ``zone_map``, and ``activity_map``. Without a sessions column, explicitly set
    ``row_grain`` to ``event``. ``count_overrides`` may contain explicit numeric
    corrections bound to a source SHA256, sheet, row, exact original value, and
    explanation. Any relevant invalid row blocks final totals. ``loaded`` may
    be a snapshot returned by load_file to avoid reparsing the same source.
    """
    result = {"status": "blocked", "blockers": [], "warnings": [], "source": {}, "period": {"year": year, "quarter": quarter}, "counts": {"read": 0, "included": 0, "excluded": 0, "rejected": 0}, "center_rows": [], "zone_totals": [], "totals": None, "included_rows": [], "excluded_rows": [], "rejected_rows": [], "ignored_rows": [], "ignored_row_count": 0, "duplicates": [], "applied_count_overrides": [], "conservation": {"passed": False}}
    try:
        start, end = quarter_bounds(year, quarter)
        result["period"].update({"start_inclusive": start.isoformat(), "end_exclusive": end.isoformat(), "calendar": "calendar year"})
        if not isinstance(mapping, dict):
            raise SourceError("An explicit mapping object is required.")
        columns = mapping.get("columns")
        if not isinstance(columns, dict):
            raise SourceError("mapping.columns must explicitly name the source headers.")
        required = ("date", "zone", "center", "activity", "participants")
        if any(not isinstance(columns.get(field), str) or not columns[field].strip() for field in required):
            raise SourceError("Explicit source headers are required for date, zone, center, activity, and participants.")
        if not columns.get("sessions") and mapping.get("row_grain") != "event":
            raise SourceError("Map a sessions column or explicitly set row_grain to event (one session per source row).")
        zones = _alias_map(mapping.get("zone_map"), ZONES, "zone_map")
        activities = _alias_map(mapping.get("activity_map"), ACTIVITIES, "activity_map")
        source, tables = _load(path, mapping) if loaded is None else loaded
        source = dict(source)
        result["source"] = source
        sheet_name = mapping.get("sheet_name")
        if sheet_name is None:
            if len(tables) != 1:
                raise SourceError("Workbook has multiple sheets; set sheet_name explicitly.")
            table = tables[0]
        else:
            matches = [table for table in tables if table["name"] == sheet_name]
            if len(matches) != 1:
                raise SourceError(f"Source worksheet {sheet_name!r} was not found uniquely.")
            table = matches[0]
        source["sheet_name"] = table["name"]
        header_number = mapping.get("header_row", 1)
        if isinstance(header_number, bool) or not isinstance(header_number, int) or header_number < 1:
            raise SourceError("header_row must be a positive 1-based row number.")
        header_matches = [row for row in table["rows"] if row["row_number"] == header_number]
        if len(header_matches) != 1:
            raise SourceError(f"Header row {header_number} does not exist.")
        headers = header_matches[0]["values"]
        source["header_row"] = header_number
        source["headers"] = headers
        indices = {}
        for field, header in columns.items():
            if field not in (*required, "sessions") or not header:
                continue
            matches = [index for index, name in enumerate(headers) if name == header]
            if len(matches) != 1:
                raise SourceError(f"Mapped header {header!r} for {field} must occur exactly once; found {len(matches)}.")
            indices[field] = matches[0]
        if len(set(indices.values())) != len(indices):
            raise SourceError("Each mapped field must use a distinct source column.")
        count_overrides = _validated_count_overrides(mapping, source, table, indices["participants"], header_number)
        if not columns.get("sessions"):
            result["warnings"].append("One session per source row is used because mapping.row_grain is explicitly event.")
        if table["formula_cells"]:
            result["warnings"].append("Workbook formula cells use source-supplied cached values and have not been recalculated.")
        duplicate_groups = defaultdict(list)
        for raw in table["rows"]:
            if raw["row_number"] <= header_number:
                continue
            values = raw["values"]
            if not any(_present(value) for value in values):
                continue
            provenance = {"file_sha256": source["sha256"], "sheet": table["name"], "row_number": raw["row_number"]}
            for name in ("source_line_start", "source_line_end"):
                if name in raw:
                    provenance[name] = raw[name]
            record = {"source": provenance, "raw_values": raw["raw_values"], "interpreted_values": list(raw["values"]), "formulas": raw["formulas"]}
            if not any(_present(values[index]) for index in indices.values() if index < len(values)):
                # A financial formula or other unrelated column may contain
                # zero on otherwise empty form rows. It is not an event when
                # every explicitly mapped reporting field is blank.
                result["ignored_rows"].append({**record, "reason": "all_mapped_reporting_fields_blank"})
                continue
            result["counts"]["read"] += 1

            def value(field):
                index = indices[field]
                return values[index] if index < len(values) else None

            try:
                raw_activity = value("activity")
                if raw_activity is None or not str(raw_activity).strip():
                    raise SourceError("Missing activity; reporting relevance cannot be determined.")
                activity = activities.get(_key(raw_activity))
                if activity is None:
                    result["excluded_rows"].append({**record, "reason": "unrelated_activity", "activity": raw_activity})
                    continue
                event_date = _parse_date(value("date"), mapping)
                if not start <= event_date < end:
                    result["excluded_rows"].append({**record, "reason": "outside_reporting_period", "date": event_date.isoformat(), "activity": activity})
                    continue
                raw_zone = value("zone")
                zone = zones.get(_key(raw_zone)) if raw_zone is not None else None
                if zone is None:
                    raise SourceError(f"Unknown or missing zone {raw_zone!r}; add its verified mapping to zone_map.")
                raw_center = value("center")
                if raw_center is None or not str(raw_center).strip():
                    raise SourceError("Missing center.")
                override = count_overrides.get(raw["row_number"])
                participants = override["participants"] if override else _count(value("participants"), "participants")
                sessions = _count(value("sessions"), "sessions") if "sessions" in indices else 1
                normalized = {**record, "date": event_date.isoformat(), "zone": zone, "center": str(raw_center).strip(), "activity": activity, "raw_activity": raw_activity, "participants": participants, "sessions": sessions}
                if override:
                    normalized["count_override"] = override.copy()
                    result["applied_count_overrides"].append(override.copy())
                result["included_rows"].append(normalized)
                duplicate_key = (normalized["date"], zone, _key(normalized["center"]), activity, participants, sessions)
                duplicate_groups[duplicate_key].append(provenance)
            except SourceError as exc:
                rejected = {**record, "reason": str(exc)}
                result["rejected_rows"].append(rejected)
                result["blockers"].append({"code": "invalid_source_row", "message": str(exc), "source": provenance})
        result["counts"].update({"included": len(result["included_rows"]), "excluded": len(result["excluded_rows"]), "rejected": len(result["rejected_rows"])})
        result["ignored_row_count"] = len(result["ignored_rows"])
        if result["applied_count_overrides"]:
            result["warnings"].append("Explicit participant count corrections were applied; original source values, file fingerprints, and explanations are retained in applied_count_overrides.")
        result["duplicates"] = [{"date": key[0], "zone": key[1], "center": key[2], "activity": key[3], "participants": key[4], "sessions": key[5], "source_rows": sources, "policy": "included; possible duplicate requires review"} for key, sources in duplicate_groups.items() if len(sources) > 1]
        if result["duplicates"]:
            result["warnings"].append("Possible duplicate source rows are included in totals and flagged for review; no rows were discarded.")
        centers = _summary(result["included_rows"], ("zone", "center", "activity"))
        zone_totals = _summary(result["included_rows"], ("zone", "activity"))
        totals = {"participants": sum(row["participants"] for row in result["included_rows"]), "sessions": sum(row["sessions"] for row in result["included_rows"]), "source_rows": len(result["included_rows"])}
        conservation = {
            "source_participants": totals["participants"], "center_participants": sum(row["participants"] for row in centers), "zone_participants": sum(row["participants"] for row in zone_totals),
            "source_sessions": totals["sessions"], "center_sessions": sum(row["sessions"] for row in centers), "zone_sessions": sum(row["sessions"] for row in zone_totals),
            "source_rows": result["counts"]["read"], "classified_rows": sum(result["counts"][key] for key in ("included", "excluded", "rejected")),
        }
        conservation["passed"] = (conservation["source_participants"] == conservation["center_participants"] == conservation["zone_participants"] and conservation["source_sessions"] == conservation["center_sessions"] == conservation["zone_sessions"] and conservation["source_rows"] == conservation["classified_rows"])
        result["conservation"] = conservation
        if not result["included_rows"] and not result["blockers"]:
            result["blockers"].append({"code": "no_matching_records", "message": "No included activity records match the explicitly selected reporting quarter."})
        if result["blockers"]:
            result.update({"provisional_center_rows": centers, "provisional_zone_totals": zone_totals, "provisional_totals": totals})
        else:
            result.update({"status": "ready", "center_rows": centers, "zone_totals": zone_totals, "totals": totals})
        return result
    except (SourceError, OSError, ValueError, TypeError, zipfile.BadZipFile) as exc:
        result["blockers"].append({"code": "configuration_or_source_error", "message": str(exc)})
        return result
